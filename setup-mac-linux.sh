#!/bin/sh
# Sets up, builds and flashes the gauge cluster on macOS and Linux.
# Run it in a terminal:  sh setup-mac-linux.sh
cd "$(dirname "$0")" || exit 1

for python in python3.12 python3.13 python3.11 python3.10 python3; do
    # Fails for the macOS placeholder too, when Apple's command line tools are missing.
    if "$python" -c 'import sys, venv, ensurepip; sys.exit(sys.version_info[:2] < (3, 9))' >/dev/null 2>&1; then
        exec "$python" scripts/setup_wizard.py "$@"
    fi
done

echo "Python 3.9 or newer with venv support is needed."
if [ "$(uname)" = "Darwin" ]; then
    echo "Install Python 3.12 from https://www.python.org/downloads/ and run this again."
elif command -v apt-get >/dev/null 2>&1; then
    echo "Run: sudo apt-get install python3 python3-venv git"
else
    echo "Install python3 and git with your package manager, then run this again."
fi
exit 1
