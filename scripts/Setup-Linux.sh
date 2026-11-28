#!/usr/bin/env bash
set -euo pipefail

usage() {
    cat <<'EOF'
Usage: sudo bash /opt/receipt-scraper/scripts/Setup-Linux.sh [--bind IPv4]

Install or update the systemd services and daily timer after deploying the files.
Pass a server LAN IPv4 address for direct dashboard access on a trusted network.
The default is the previously configured address, or localhost on a new install.
EOF
}

fail() { printf '%s\n' "$*" >&2; exit 1; }

app=/opt/receipt-scraper
python=$app/.venv/bin/python
credential=/etc/receipt-scraper/bws-token
state=/var/lib/receipt-scraper-bills
scraper_unit=receipt-scraper.service
web_unit=receipt-scraper-bill-web.service
timer_unit=receipt-scraper.timer
units=/etc/systemd/system
legacy_override=$units/$scraper_unit.d/50-bill-dashboard.conf
web_override=$units/$web_unit.d/50-bill-dashboard-bind.conf
deployed_units=$app/deploy/systemd

bind=127.0.0.1
if [[ $# -eq 0 ]]; then
    if [[ -f $web_override ]]; then
        bind=$(sed -n 's/^Environment=BILL_WEB_BIND=//p' "$web_override")
    fi
else
    case $1 in
        -h|--help) [[ $# -eq 1 ]] || fail 'Unexpected arguments.'; usage; exit 0 ;;
        --bind) [[ $# -eq 2 ]] || fail 'Provide one IPv4 address with --bind.'; bind=$2 ;;
        *) usage >&2; exit 2 ;;
    esac
fi

[[ $bind =~ ^([0-9]{1,3}\.){3}[0-9]{1,3}$ && $bind != 0.0.0.0 ]] ||
    fail 'Use localhost (127.0.0.1) or a specific LAN IPv4 address.'
[[ $EUID -eq 0 ]] || fail 'Run this script with sudo on the Linux server.'
if [[ $bind != 127.0.0.1 ]]; then
    ip -o -4 addr show | awk -v address="$bind" '
        { split($4, parts, "/"); if (parts[1] == address) found = 1 }
        END { exit !found }
    ' || fail "The server does not have IPv4 address $bind."
fi

[[ -x $python && -f $app/src/bill_web.py && -f $app/scripts/receiptctl.sh &&
   -f $deployed_units/$scraper_unit && -f $deployed_units/$web_unit && -f $deployed_units/$timer_unit ]] ||
    fail 'Deploy the receipt scraper before running setup.'
[[ -s $credential ]] || fail 'Provision the scraper Bitwarden runtime credential before running setup.'

cd "$app"
runuser -u receipt-scraper -- "$python" -c 'import click, flask, googleapiclient, pymupdf, waitress' ||
    fail 'Install the deployed Python requirements before running setup.'
if ! command -v tesseract >/dev/null || ! tesseract --list-langs | grep -x eng >/dev/null; then
    apt-get update
    apt-get install -y tesseract-ocr tesseract-ocr-eng
fi

install -d -m 0755 "${web_override%/*}" /usr/local/bin
cat > "$web_override" <<EOF
[Service]
Environment=BILL_WEB_BIND=$bind
EOF
install -m 0644 "$deployed_units/$scraper_unit" "$deployed_units/$web_unit" "$deployed_units/$timer_unit" "$units/"
install -m 0755 "$app/scripts/receiptctl.sh" /usr/local/bin/receiptctl
rm -f -- "$legacy_override"
systemctl daemon-reload
scraper_start=$(systemctl show -p ExecStart --value "$scraper_unit")
if [[ $scraper_start == *'src.main bill-report'* ]]; then
    fail 'A custom scraper override still starts bill-report. Remove that duplicate command and rerun setup.'
fi
systemctl enable "$web_unit"
systemctl restart "$web_unit"

url=http://$bind:8088/
# Verify the web process even on a fresh host, where neither run nor import has created SQLite.
if ! /usr/bin/python3 -I - "${url}favicon.svg" <<'PY'
import sys
import time
from urllib.error import URLError
from urllib.request import ProxyHandler, Request, build_opener

opener = build_opener(ProxyHandler({}))
for attempt in range(10):
    try:
        with opener.open(Request(sys.argv[1], method='HEAD'), timeout=2) as response:
            if response.status == 200:
                break
            last_error = f'HTTP {response.status}'
    except (URLError, OSError) as error:
        last_error = error
    if attempt < 9:
        time.sleep(1)
else:
    sys.exit(f'Dashboard health check failed: {last_error}')
PY
then
    fail "Check the web service with: journalctl -u $web_unit -n 40 --no-pager"
fi

systemctl enable "$timer_unit"
systemctl restart "$timer_unit"

printf 'Dashboard listening at %s\nSQLite database: %s/bills.sqlite3\n' "$url" "$state"
if [[ ! -f $state/bills.sqlite3 ]]; then
    printf '%s\n' 'Run receiptctl run to collect Gmail receipts and populate the dashboard, or receiptctl import for Drive only.'
fi
if [[ $bind == 127.0.0.1 ]]; then
    printf '%s\n' 'From your computer: ssh -N -L 8088:127.0.0.1:8088 scraper'
fi
