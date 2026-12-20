#!/bin/sh
# Thin SSH entry point: host service controls plus local appliance diagnostics.
set -eu
if [ "$(id -u)" -ne 0 ]; then
    exec sudo /usr/local/bin/gatewayctl "$@"
fi
if [ "$#" -eq 0 ]; then
    set -- status
fi
case "$1" in
    tailscale-status)
        shift
        exec tailscale status "$@"
        ;;
    tailscale-netcheck)
        shift
        exec tailscale netcheck "$@"
        ;;
    logs-tailscale)
        exec journalctl -u tailscaled --no-pager -n 60
        ;;
    logs-tailscale-policy)
        exec journalctl -u home-gateway-tailscale-policy --no-pager -n 60
        ;;
    retry-tailscale-policy)
        systemctl reset-failed home-gateway-tailscale-policy
        exec systemctl restart home-gateway-tailscale-policy
        ;;
    logs-system)
        exec journalctl -u home-gateway -u home-gateway-dns --no-pager -n 60
        ;;
    start)
        systemctl reset-failed home-gateway home-gateway-dns
        exec systemctl start home-gateway-dns home-gateway
        ;;
    stop)
        exec systemctl stop home-gateway
        ;;
esac
root="${HOME_GATEWAY_ROOT:-/opt/home-gateway}"
python="${HOME_GATEWAY_PYTHON:-/usr/bin/python3}"
export HOME_GATEWAY_DATA="$root/data"
export HOME_GATEWAY_CONFIG="$root/config/gateway.yaml"
exec "$python" "$root/image/diagnostics.py" "$@"
