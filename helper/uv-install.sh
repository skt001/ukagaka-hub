#!/usr/bin/env bash
# uv-install.sh -- install uv for this (WSL/Linux) environment.
#
# Downloads the official uv installer from astral.sh, reports where it was
# saved, and runs it only after confirmation. The Windows uv is a separate
# installation; on Windows use the uv install BAT in this folder instead.

set -euo pipefail

if command -v uv >/dev/null 2>&1; then
    echo "uv is already installed: $(uv --version)"
    echo "To update an installer-managed uv, run: uv self update"
    exit 0
fi

installer=$(mktemp)
trap 'rm -f "$installer"' EXIT

echo "Downloading the official uv installer: https://astral.sh/uv/install.sh"
if command -v curl >/dev/null 2>&1; then
    curl -LsSf https://astral.sh/uv/install.sh -o "$installer"
elif command -v wget >/dev/null 2>&1; then
    wget -qO "$installer" https://astral.sh/uv/install.sh
else
    echo "Neither curl nor wget was found." >&2
    exit 1
fi

echo "Saved to: $installer ($(wc -c < "$installer") bytes). You can inspect it first."
printf "Run the installer now? [y/N] "
read -r answer
case "$answer" in
    y | Y | yes | YES) ;;
    *)
        echo "Stopped. The installer was not run."
        exit 0
        ;;
esac

sh "$installer"

if command -v uv >/dev/null 2>&1; then
    echo "Installed: $(uv --version)"
elif [ -x "$HOME/.local/bin/uv" ]; then
    echo "Installed: $("$HOME/.local/bin/uv" --version)"
    echo "Open a new terminal so that ~/.local/bin is on your PATH."
else
    echo "The installer finished. See its messages above and check your PATH."
fi
