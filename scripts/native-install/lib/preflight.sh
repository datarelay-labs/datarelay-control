#!/usr/bin/env bash
# Read-only platform admission. The host-probe entrypoint supplies actual facts.
# The pure checker accepts explicit observations for deterministic fixture tests.

native_os_value() {
    local file="$1" key="$2" line value="" count=0
    [[ -r "$file" ]] || return 1
    while IFS= read -r line || [[ -n "$line" ]]; do
        if [[ "$line" == "$key="* ]]; then
            count=$((count + 1))
            value="${line#*=}"
        fi
    done < "$file"
    [[ "$count" -eq 1 ]] || return 1
    if [[ "$value" == \"*\" || "$value" == \'*\' ]]; then
        value="${value:1:${#value}-2}"
    fi
    printf '%s\n' "$value"
}

native_check_platform() {
    local os_file="$1" arch="$2" init="$3" systemd="$4" python="$5"
    local id="" version="" systemd_major="" failed=0
    id=$(native_os_value "$os_file" ID) || id=""
    version=$(native_os_value "$os_file" VERSION_ID) || version=""
    if [[ "$id" == ubuntu && "$version" == 24.04 ]]; then
        printf 'PASS OS: Ubuntu 24.04 LTS\n'
    else
        printf 'FAIL OS: Ubuntu 24.04 LTS required\n'
        failed=1
    fi
    if [[ "$arch" == x86_64 ]]; then
        printf 'PASS architecture: x86_64\n'
    else
        printf 'FAIL architecture: x86_64 required\n'
        failed=1
    fi
    if [[ "$init" == systemd ]]; then
        printf 'PASS PID 1: systemd\n'
    else
        printf 'FAIL PID 1: systemd required\n'
        failed=1
    fi
    if [[ "$systemd" =~ ^systemd[[:space:]]+([0-9]{1,5})([[:space:]]|$) ]]; then
        systemd_major="${BASH_REMATCH[1]}"
    fi
    if [[ -n "$systemd_major" ]] && (( 10#$systemd_major >= 255 )); then
        printf 'PASS systemd: version >= 255\n'
    else
        printf 'FAIL systemd: version >= 255 required\n'
        failed=1
    fi
    if [[ "$python" =~ ^Python[[:space:]]3\.12\.[0-9]+$ ]]; then
        printf 'PASS Python: 3.12\n'
    else
        printf 'FAIL Python: 3.12 required\n'
        failed=1
    fi
    if (( failed )); then
        printf 'PLATFORM_PREFLIGHT=FAIL (no changes made)\n'
        return 3
    fi
    printf 'PLATFORM_PREFLIGHT=PASS (platform only; installation not qualified)\n'
}

native_probe_platform() {
    local arch="" init="" systemd="" python=""
    arch=$(uname -m 2>/dev/null) || arch=""
    IFS= read -r init < /proc/1/comm || init=""
    systemd=$(systemctl --version 2>/dev/null) || systemd=""
    systemd="${systemd%%$'\n'*}"
    python=$(python3.12 --version 2>/dev/null) || python=""
    native_check_platform /etc/os-release "$arch" "$init" "$systemd" "$python"
}
