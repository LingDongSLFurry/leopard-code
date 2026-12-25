#!/usr/bin/env bash
# Linux installer. Keep the release and the repository mirror byte-identical.
set -euo pipefail

version=1.7.0
app_digest=e2bf8b3f3ea59be979666ec45d463ea757c3121f75bea795aa96cdca997090db
repo=LingDongSLFurry/leopard-code
target_dir=${LEOPARD_BIN_DIR:-"$HOME/.local/bin"}
data_dir=${XDG_DATA_HOME:-"$HOME/.local/share"}/leopard-code
runtime="$data_dir/python-3.13.18-20261215"

die() { printf '安装失败：%s\n' "$*" >&2; exit 1; }
download() {
    curl --proto '=https' --proto-redir '=https' -fsSL --connect-timeout 10 \
        --max-time 240 -H 'Accept: application/vnd.github.raw+json' -o "$2" "$1"
}
verify() {
    local actual
    read -r actual _ < <(sha256sum < "$1")
    [[ "$actual" == "$2" ]] || die "SHA-256 校验不通过，未替换已安装的程序。"
}
usable_python() {
    "$1" -I -c 'import sys, ssl, zlib, sqlite3, tomllib, multiprocessing, ctypes; sys.exit(sys.version_info < (3,11))' \
        >/dev/null 2>&1
}
install_python() {
    local arch libc=gnu digest archive py_stage
    arch=$(uname -m)
    case "$arch" in
        arm64) arch=aarch64 ;;
        amd64) arch=x86_64 ;;
    esac
    if compgen -G '/lib/ld-musl-*.so.1' >/dev/null; then libc=musl; fi
    case "$arch-$libc" in
        x86_64-gnu) digest=ff74eb4cbfedf13968cb04545b4626bbcd1c05bf976f7dbaa625cb5143ef44b7 ;;
        aarch64-gnu) digest=6ba18019c976442543df14609e3c8d32943a85dff417900cea3fc9290a61748d ;;
        x86_64-musl) digest=f093e613b828749f8c2bfc7eee4196a0bb1f45604f505d98a48ebe1d4d536f1d ;;
        aarch64-musl) digest=4e693dc43ad086c61369faea8cb04d71fd146bf0b1b886a65f74ad26910046a8 ;;
        *) die "此架构需要预装 Python 3.11+：$arch" ;;
    esac
    command -v tar >/dev/null || die "解压独立 Python 需要 tar 和 gzip。"
    printf '正在安装独立 Python 3.13（%s / %s）…\n' "$arch" "$libc"
    archive="cpython-3.13.18%2B20261215-$arch-unknown-linux-$libc-install_only_stripped.tar.gz"
    download "https://github.com/astral-sh/python-build-standalone/releases/download/20261215/$archive" \
        "$stage/python.tar.gz" || die "无法下载独立 Python，请检查网络或预装 Python 3.11+。"
    verify "$stage/python.tar.gz" "$digest"
    mkdir -p "$data_dir"
    py_stage=$(mktemp -d "$data_dir/.python-XXXXXXXX")
    runtime_stage=$py_stage
    tar -xzf "$stage/python.tar.gz" -C "$py_stage"
    usable_python "$py_stage/python/bin/python3" || die "独立 Python 与当前系统不兼容。"
    if [[ ! -e "$runtime" ]]; then mv -T "$py_stage/python" "$runtime"; fi
    python_bin="$runtime/bin/python3"
    usable_python "$python_bin" || die "独立 Python 不可用：$runtime"
}
update_path() {
    local rc
    case ":$PATH:" in *":$target_dir:"*) return ;; esac
    printf '本终端可直接运行：%q\n' "$target_dir/leopard-code"
    [[ "$target_dir" == "$HOME/.local/bin" ]] || return 0
    local shell_path=${SHELL:-/bin/bash}
    case "${shell_path##*/}" in
        zsh) rc="${ZDOTDIR:-$HOME}/.zshrc" ;;
        bash) rc="$HOME/.bashrc" ;;
        fish)
            rc="${XDG_CONFIG_HOME:-$HOME/.config}/fish/conf.d"
            mkdir -p "$rc"
            printf '%s\n' 'fish_add_path "$HOME/.local/bin"' > "$rc/leopard-code.fish"
            return ;;
        *) rc="$HOME/.profile" ;;
    esac
    if ! grep -Fqs '# Leopard Code PATH' "$rc"; then
        printf '\n%s\n%s\n' '# Leopard Code PATH' 'export PATH="$HOME/.local/bin:$PATH"' >> "$rc"
    fi
    printf '已更新 %s，新终端可运行 leopard-code。\n' "$rc"
}
cleanup() {
    if [[ -n "${runtime_stage:-}" ]]; then rm -rf -- "$runtime_stage"; fi
    rm -rf -- "$stage"
}
main() {
    [[ $(uname -s) == Linux ]] || die "此脚本适用于 Linux。"
    printf 'Leopard Code %s\n' "$version"
    printf '%s\n' '注意：模型可直接操作主机，没有命令安全审查、人工确认或内置沙箱。' \
        '仅在充分信任模型及服务端时直接使用，否则务必在受限沙箱中运行。'
    for tool in curl sha256sum mktemp; do
        command -v "$tool" >/dev/null || die "缺少 $tool。"
    done
    mkdir -p "$target_dir"
    stage=$(mktemp -d "$target_dir/.leopard-install-XXXXXXXX")
    runtime_stage=
    trap cleanup EXIT
    local package="$stage/leopard-code.pyz" target="$target_dir/leopard-code" candidate config
    [[ ! -d "$target" ]] || die "$target 是目录。"
    if [[ -n "${LEOPARD_PACKAGE:-}" ]]; then
        cp -- "$LEOPARD_PACKAGE" "$package"
    elif ! download "https://github.com/$repo/releases/download/v$version/leopard-code-$version.pyz" "$package" 2>/dev/null; then
        printf '正在从 GitHub 仓库镜像下载…\n'
        download "https://api.github.com/repos/$repo/contents/bin/leopard-code.pyz?ref=v$version" \
            "$package" || die "无法下载 Leopard Code，请检查 GitHub 连接。"
    fi
    verify "$package" "$app_digest"
    python_bin=
    for candidate in python3 python3.14 python3.13 python3.12 python3.11 "$runtime/bin/python3"; do
        if usable_python "$candidate"; then
            python_bin=$(command -v "$candidate")
            break
        fi
    done
    if [[ -z "$python_bin" ]]; then install_python; fi
    "$python_bin" "$package" --version >/dev/null || die "运行包自检失败。"
    if [[ "$python_bin" == "$(command -v python3 || true)" ]]; then
        chmod 755 "$package"
        mv -fT "$package" "$target"
    else
        mkdir -p "$data_dir"
        local app="$data_dir/leopard-code-$version.pyz"
        mv -fT "$package" "$app"
        printf '#!/usr/bin/env bash\nexec %q %q "$@"\n' "$python_bin" "$app" > "$stage/launcher"
        chmod 755 "$stage/launcher"
        mv -fT "$stage/launcher" "$target"
    fi
    printf '✓ 安装完成：%s\n' "$target"
    update_path
    config=$("$target" config path)
    if [[ -e "$config" ]]; then
        printf '已保留原配置。运行 leopard-code 开始对话。\n'
    elif [[ -t 1 && "${LEOPARD_NO_SETUP:-0}" != 1 ]] && ( : </dev/tty ) 2>/dev/null; then
        "$target" setup </dev/tty
    else
        printf '请在交互终端运行 leopard-code setup 配置模型。\n'
    fi
}
main
