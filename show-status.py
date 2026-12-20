"""Compatibility entry point; the gateway installation owns diagnostics."""
import subprocess

raise SystemExit(subprocess.call(['/usr/local/bin/gatewayctl', 'status', '--json']))
