#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
out=$(mktemp -d ./transfer-test.XXXXXX)
trap 'rm -rf "$out"' EXIT
src=app/src/main/kotlin/com/omnidown/omnidown_client
sources=("$src/Transfers.kt" "$src/VaultCrypto.kt" "$src/MuxTiming.kt" tests/TransferTest.kt)
args=()
if [[ -n "${ANDROID_JAR:-}" ]]; then
    sources+=("$src/DownloadService.kt" "$src/MediaFiles.kt" "$src/SecureVault.kt" tests/SecureVaultTest.kt)
    args+=(-classpath "$ANDROID_JAR")
fi
if command -v kotlinc >/dev/null; then
    kotlinc "${args[@]}" "${sources[@]}" -include-runtime -d "$out/tests.jar"
    runtime="$out/tests.jar"
else
    cache="${GRADLE_USER_HOME:-$HOME/.gradle}/caches/modules-2/files-2.1"
    cp=$(find "$cache" -name '*.jar' | grep -E '/(kotlin-(compiler-embeddable|stdlib|script-runtime|reflect)|kotlinx-coroutines-core-jvm|trove4j|annotations)-[0-9].*jar$' | paste -sd: -)
    java -cp "$cp" org.jetbrains.kotlin.cli.jvm.K2JVMCompiler -no-stdlib -no-reflect \
        -classpath "$cp:${ANDROID_JAR:-}" "${sources[@]}" -d "$out"
    runtime="$cp:$out"
fi
java -cp "$runtime" com.omnidown.omnidown_client.TransferTestKt
if [[ -n "${ANDROID_JAR:-}" ]]; then
    java -cp "$runtime:$ANDROID_JAR" com.omnidown.omnidown_client.SecureVaultTestKt
fi
