#!/usr/bin/env bash
set -euo pipefail

usage() {
    cat <<'EOF'
Usage: sudo bash /opt/receipt-scraper/scripts/Setup-BillDashboard.sh [--bind IPv4]

Set up the bill dashboard on an existing Debian/Ubuntu receipt-scraper host.
With no --bind, listen on localhost for access through SSH or a reverse proxy.
Pass a specific server LAN IPv4 address for direct access on a trusted network.
Rerunning the script applies the requested bind and refreshes the existing database.
EOF
}

fail() { printf '%s\n' "$*" >&2; exit 1; }

bind=127.0.0.1
case ${1:-} in
    '') ;;
    -h|--help) usage; exit 0 ;;
    --bind) [[ $# -eq 2 ]] || fail 'Provide one IPv4 address with --bind.'; bind=$2 ;;
    *) usage >&2; exit 2 ;;
esac

[[ $bind =~ ^([0-9]{1,3}\.){3}[0-9]{1,3}$ && $bind != 0.0.0.0 ]] ||
    fail 'Use localhost (127.0.0.1) or a specific LAN IPv4 address.'
[[ $EUID -eq 0 ]] || fail 'Run this script with sudo on the Linux server.'
if [[ $bind != 127.0.0.1 ]]; then
    ip -o -4 addr show | awk -v address="$bind" '
        { split($4, parts, "/"); if (parts[1] == address) found = 1 }
        END { exit !found }
    ' || fail "The server does not have IPv4 address $bind."
fi

app=/opt/receipt-scraper
python=$app/.venv/bin/python
credential=/etc/receipt-scraper/bws-token
state_name=receipt-scraper-bills
state=/var/lib/$state_name
scraper_unit=receipt-scraper.service
web_unit=receipt-scraper-bill-web.service
units=/etc/systemd/system
import_override=$units/$scraper_unit.d/50-bill-dashboard.conf
web_override=$units/$web_unit.d/50-bill-dashboard-bind.conf
deployed_unit=$app/deploy/systemd/$web_unit

[[ -x $python && -f $app/src/bill_web.py && -f $deployed_unit ]] ||
    fail 'Deploy the updated receipt scraper before running this setup.'
[[ -s $credential ]] || fail 'Set up the existing scraper Bitwarden runtime credential first.'
[[ $(systemctl show -p LoadState --value "$scraper_unit") == loaded &&
   $(systemctl show -p Type --value "$scraper_unit") == oneshot ]] ||
    fail 'The existing receipt-scraper.service must be installed as a oneshot service.'
if [[ ! -f $import_override ]] &&
    [[ $(systemctl show -p ExecStart --value "$scraper_unit") == *'src.main bill-report'* ]]; then
    fail 'A bill-report command already exists in the scraper service. Remove the manual dashboard drop-in before running setup to avoid adding it twice.'
fi

cd "$app"
runuser -u receipt-scraper -- "$python" -c 'import click, flask, googleapiclient, pymupdf, waitress' ||
    fail 'Install the deployed Python requirements before running setup.'
if ! command -v tesseract >/dev/null || ! tesseract --list-langs | grep -x eng >/dev/null; then
    apt-get update
    apt-get install -y tesseract-ocr tesseract-ocr-eng
fi

printf '%s\n' 'Running the initial dashboard import from Drive...'
# Use a separate transient service to load the same credential without running Gmail processing.
systemd-run --wait --collect --pipe \
    --property=User=receipt-scraper --property=Group=receipt-scraper \
    --property="WorkingDirectory=$app" --property="LoadCredential=bws-token:$credential" \
    --property="StateDirectory=$state_name" --property=StateDirectoryMode=0700 \
    --property=ProtectSystem=strict --property=NoNewPrivileges=true \
    "$python" -m src.main bill-report --no-html --data-dir "$state"

install -d -m 0755 "${import_override%/*}" "${web_override%/*}"
cat > "$import_override" <<EOF
[Service]
StateDirectory=$state_name
StateDirectoryMode=0700
ExecStart=$python -m src.main bill-report --no-html --data-dir $state
EOF
cat > "$web_override" <<EOF
[Service]
Environment=BILL_WEB_BIND=$bind
EOF
install -m 0644 "$deployed_unit" "$units/$web_unit"
systemctl daemon-reload
systemctl enable "$web_unit"
systemctl restart "$web_unit"

url=http://$bind:8088/
if ! /usr/bin/python3 -I - "$url" <<'PY'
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

printf 'Dashboard ready at %s\nSQLite database: %s/bills.sqlite3\n' "$url" "$state"
if [[ $bind == 127.0.0.1 ]]; then
    printf '%s\n' 'From your computer: ssh -N -L 8088:127.0.0.1:8088 scraper'
fi
if ! systemctl is-active --quiet receipt-scraper.timer; then
    printf '%s\n' 'The existing receipt-scraper.timer is inactive. Enable it if you want scheduled refreshes.'
fi
