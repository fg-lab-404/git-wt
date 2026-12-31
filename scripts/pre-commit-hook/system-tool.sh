#!/usr/bin/env bash
# Install or run tools that come from the system package manager.
#   system-tool.sh install <tool>...      install missing tools, or print how to install them
#   system-tool.sh run <tool> [args...]   run <tool>, or fail with how to install it
# Runs under macOS /bin/bash 3.2.
set -euo pipefail

package_manager() {
    local candidates manager
    case "$(uname -s)" in
        Darwin) candidates="brew port" ;;
        Linux) candidates="apt-get dnf pacman zypper apk" ;;
        *) return 0 ;;
    esac
    for manager in $candidates; do
        if command -v "$manager" >/dev/null; then
            echo "$manager"
            return 0
        fi
    done
}

package_name() {
    local tool="$1" manager="$2"
    case "$tool:$manager" in
        shellcheck:dnf | shellcheck:zypper) echo ShellCheck ;;
        *) echo "$tool" ;;
    esac
}

install_page() {
    case "$1" in
        shellcheck) echo "https://github.com/koalaman/shellcheck#installing" ;;
    esac
}

install_command() {
    local tool="$1" manager="$2" package
    package="$(package_name "$tool" "$manager")"
    case "$manager" in
        brew) echo "brew install $package" ;;
        port) echo "sudo port install $package" ;;
        apt-get) echo "sudo apt-get install $package" ;;
        dnf) echo "sudo dnf install $package" ;;
        pacman) echo "sudo pacman -S $package" ;;
        zypper) echo "sudo zypper install $package" ;;
        apk) echo "sudo apk add $package" ;;
        *) echo "see $(install_page "$tool")" ;;
    esac
}

install_tools() {
    local manager tool missing=()
    manager="$(package_manager)"
    for tool in "$@"; do
        if command -v "$tool" >/dev/null; then
            continue
        fi
        # Homebrew is the only manager run automatically.
        if [[ "$manager" == brew ]]; then
            brew install "$(package_name "$tool" brew)"
        else
            missing+=("$tool")
        fi
    done
    if ((${#missing[@]} == 0)); then
        return 0
    fi
    echo "Install these tools:"
    for tool in "${missing[@]}"; do
        echo "  $tool: $(install_command "$tool" "$manager")"
    done
}

run_tool() {
    local tool="${1:?usage: $0 run <tool> [args...]}"
    shift
    if ! command -v "$tool" >/dev/null; then
        {
            echo "error: $tool is not installed. Install it:"
            echo "  $(install_command "$tool" "$(package_manager)")"
        } >&2
        exit 1
    fi
    exec "$tool" "$@"
}

case "${1:-}" in
    install)
        shift
        install_tools "$@"
        ;;
    run)
        shift
        run_tool "$@"
        ;;
    *)
        echo "usage: $0 install <tool>... | run <tool> [args...]" >&2
        exit 2
        ;;
esac
