#!/usr/bin/env bash
set -euo pipefail
[[ ${GITHUB_ACTIONS:-} == true && ${RUNNER_OS:-} == Linux && ${STORAGE_RUNNER:-} == github-hosted ]]
cd "$(dirname "$0")/../../build/app/outputs"

prop() { adb -e shell getprop "$1" | tr -d '\r'; }
[[ $(prop ro.kernel.qemu) == 1 && $(prop ro.build.version.sdk) == 35 && $(prop ro.product.cpu.abi) == x86_64 ]]
adb -e install -t flutter-apk/app-debug.apk
adb -e install -t apk/androidTest/debug/app-debug-androidTest.apk

app=com.omnidown.omnidown_client
key=$(tr -d '-' < /proc/sys/kernel/random/uuid)
phase() {
    local output
    output=$(adb -e shell am instrument -w -e key "$key" -e phase "$1" "$app.test/$app.StorageCheck")
    printf '%s\n' "$output"
    # am instrument can exit zero even on a crash or assertion failure.
    grep -Fxq "INSTRUMENTATION_RESULT: passed=$1" <<< "$output"
    grep -Fxq 'INSTRUMENTATION_CODE: -1' <<< "$output"
}
trap 'phase cleanup' EXIT
phase publish
adb -e shell am force-stop "$app"
phase recover
trap - EXIT
phase cleanup
