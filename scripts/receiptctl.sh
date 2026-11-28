#!/bin/sh
set -eu

usage() {
    cat <<'EOF'
Usage: receiptctl COMMAND

  setup [--bind IPv4]  Install or update the services and daily timer
  status               Show the scraper, dashboard, and next scheduled run
  logs [-f]            Show recent scraper and dashboard logs, or follow live
  run                  Collect Gmail receipts, import Drive bills, and send the summary
  import [--year YYYY | --all-years]
                       Import Drive bills from January 1 of this year through today by default
  restart-web          Restart the dashboard web service
EOF
}

invalid_usage() {
    usage >&2
    exit 2
}

scraper=receipt-scraper.service
web=receipt-scraper-bill-web.service
timer=receipt-scraper.timer
app=/opt/receipt-scraper
state=receipt-scraper-bills

command=${1:-help}
if [ "$#" -gt 0 ]; then
    shift
fi

case "$command" in
    help|-h|--help)
        [ "$#" -eq 0 ] || invalid_usage
        usage
        ;;
    setup)
        exec sudo bash "$app/scripts/Setup-Linux.sh" "$@"
        ;;
    status)
        [ "$#" -eq 0 ] || invalid_usage
        systemctl show --no-pager --property=Id,ActiveState,SubState,Result "$scraper" "$web"
        exec systemctl list-timers --all --no-pager "$timer"
        ;;
    logs)
        case "$#:${1-}" in
            0:) ;;
            1:-f|1:--follow) set -- --follow ;;
            *) invalid_usage ;;
        esac
        exec sudo journalctl --unit="$scraper" --unit="$web" --lines=60 --no-pager "$@"
        ;;
    run)
        [ "$#" -eq 0 ] || invalid_usage
        exec sudo systemctl start "$scraper"
        ;;
    import)
        case "$#:${1-}:${2-}" in
            2:--year:0000) invalid_usage ;;
            0::|1:--all-years:|2:--year:[0-9][0-9][0-9][0-9]) ;;
            *) invalid_usage ;;
        esac
        exec sudo systemd-run --wait --collect --pipe \
            --property=User=receipt-scraper --property=Group=receipt-scraper \
            --property="WorkingDirectory=$app" \
            --property=LoadCredential=bws-token:/etc/receipt-scraper/bws-token \
            --property="StateDirectory=$state" --property=StateDirectoryMode=0700 \
            --property=ProtectSystem=strict --property=NoNewPrivileges=true \
            "$app/.venv/bin/python" -m src.main bill-report --no-html --data-dir "/var/lib/$state" "$@"
        ;;
    restart-web)
        [ "$#" -eq 0 ] || invalid_usage
        exec sudo systemctl restart "$web"
        ;;
    *)
        invalid_usage
        ;;
esac
