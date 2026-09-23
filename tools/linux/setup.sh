#!/usr/bin/env bash
# Install the native runtime. Run as a dedicated non-root user with sudo.
set -euo pipefail
umask 077
project_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd -P)"
cd "$project_root"
if [[ "$(id -u)" == 0 ]]; then
    echo 'Run as a dedicated non-root user with sudo, not as root.' >&2
    exit 1
fi
if [[ "$project_root" =~ [[:space:]:%] ]]; then
    echo 'Use a project path without whitespace, colons or percent signs.' >&2
    exit 1
fi
if [[ "$(uname -m)" != x86_64 ]]; then
    echo 'This native setup currently supports x86_64 only.' >&2
    exit 1
fi
source /etc/os-release
echo "Native setup: ${PRETTY_NAME:-$ID} / x86_64 (no Docker)"
if [[ "$ID" == centos && "$VERSION_ID" == 8* ]]; then
    echo 'WARNING: CentOS Linux 8 is EOL. Working BaseOS/AppStream/EPEL repositories are required.'
    echo 'This script will NOT replace repositories, disable SELinux, or replace glibc.'
    package_kind=rpm
    sudo dnf install -y curl ca-certificates git tar gzip unzip binutils \
        xorg-x11-server-Xvfb xorg-x11-xauth xorg-x11-utils openbox x11vnc novnc python3-websockify \
        xdotool wmctrl xclip gnome-screenshot gnome-keyring dbus-daemon dbus-tools \
        glib2 libsecret liberation-fonts fontconfig tcl tk \
        libX11 libXext libXrender libXtst libXi libXrandr libXcomposite libXdamage \
        libxcb libxkbcommon-x11 xcb-util-wm xcb-util-image xcb-util-keysyms xcb-util-renderutil \
        nss nspr gtk3 atk at-spi2-atk cups-libs mesa-libgbm mesa-dri-drivers alsa-lib libatomic \
        rpm-build google-noto-sans-cjk-ttc-fonts glibc-langpack-zh
elif [[ "$ID" == ubuntu && "$VERSION_ID" == 24.04 ]]; then
    package_kind=deb
    sudo apt-get update
    sudo apt-get install -y --no-install-recommends curl ca-certificates git tar gzip unzip binutils \
        xvfb xauth x11-utils openbox x11vnc novnc websockify xdotool wmctrl xclip \
        gnome-screenshot gnome-keyring dbus-user-session libglib2.0-bin libsecret-tools \
        fonts-noto-cjk tcl tk libxcb-icccm4 libxcb-image0 libxcb-keysyms1 libxcb-render-util0 \
        libxcb-xkb1 libxkbcommon-x11-0 libxcb-xinerama0 libxcb-cursor0 libgtk-3-0t64 \
        libnss3 libasound2t64 libgbm1 libgl1
else
    echo "Unsupported automatic setup: $ID $VERSION_ID. CentOS 8.x / Ubuntu 24.04 only." >&2
    exit 1
fi

mkdir -p .runtime/linux/downloads .runtime/linux/bin
download_dir="$project_root/.runtime/linux/downloads"
uv_binary="$project_root/.runtime/linux/bin/uv"
if [[ ! -x "$uv_binary" ]]; then
    curl --fail --location --retry 2 https://astral.sh/uv/install.sh -o "$download_dir/uv-install.sh"
    UV_INSTALL_DIR="$project_root/.runtime/linux/bin" UV_NO_MODIFY_PATH=1 sh "$download_dir/uv-install.sh"
fi
export PATH="$project_root/.runtime/linux/bin:$PATH"
export PYTHONUTF8=1
export UV_COMPILE_BYTECODE=0
export UV_CONCURRENT_DOWNLOADS=2 UV_CONCURRENT_BUILDS=1

if [[ ! -f lib/wechat-ai/pyproject.toml ]]; then
    git submodule update --init --recursive
fi
if [[ ! -f lib/wechat-ai/pyproject.toml ]]; then
    echo 'Pinned upstream source is missing; initialize lib/wechat-ai first.' >&2
    exit 1
fi

if [[ ! -x /usr/bin/wechat ]]; then
    wechat_package="$download_dir/wechat.$package_kind"
    curl --fail --location --retry 2 \
        "https://dldir1v6.qq.com/weixin/Universal/Linux/WeChatLinux_x86_64.$package_kind" -o "$wechat_package"
    if [[ "$package_kind" == rpm ]]; then
        # The vendor RPM uses a generic font package name absent on CentOS 8.
        # Install a dependency-only alias backed by the actual distro font.
        rpmbuild --define "_topdir $download_dir/font-rpm" -bb tools/linux/centos-fonts-compat.spec
        sudo dnf install -y "$download_dir/font-rpm/RPMS/noarch/wechat-points-noto-compat-1-1.noarch.rpm"
        # Let RPM dependency checks fail rather than replacing core system libraries.
        sudo dnf install -y "$wechat_package"
    else
        sudo apt-get install -y "$wechat_package"
    fi
fi
if ldd /opt/wechat/wechat 2>&1 | grep -q 'not found'; then
    echo 'WeChat native libraries are missing; fix the RPM/DEB dependencies before continuing.' >&2
    exit 1
fi

"$uv_binary" python install 3.12
"$uv_binary" sync --locked --python 3.12
if [[ ! -x .venv-bot/bin/python ]]; then
    "$uv_binary" venv --python 3.12 .venv-bot
fi
# Match the project's compatibility constraints while installing upstream's CPU-only stack.
"$uv_binary" pip install --python .venv-bot/bin/python \
    --find-links https://download.pytorch.org/whl/cpu/torch/ \
    --find-links https://download.pytorch.org/whl/cpu/torchvision/ \
    -r lib/wechat-ai/requirements.txt 'mcp<2' 'pydantic-settings==2.10.1'
"$uv_binary" pip install --python .venv-bot/bin/python --no-deps \
    -e lib/wechat-ai -e src/plugins/group-stats-plugin

KDOCS_CLI_DIR="$project_root/.runtime/linux/bin" bash lib/kdocs/scripts/setup.sh
bash tools/linux/run.sh install-services
echo 'Native setup complete. Next: bash tools/linux/run.sh start'
echo 'Then use login (WeChat), kdocs-login (WPS), check-recipient and a local-only publication.'
