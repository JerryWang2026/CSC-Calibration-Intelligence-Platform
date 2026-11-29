#!/usr/bin/env bash
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
VERSION=17.12
SHA256=9cf136a703d8ee2f83465c43be4e9e8e7930c82b0bfba13be7e2537be769ac55
ARCHIVE_SIZE=22292547
PREFIX="$ROOT/.local/postgresql"
BUILD="$ROOT/.local/build"
ARCHIVE="postgresql-$VERSION.tar.bz2"
LOG="$BUILD/postgresql-build.log"

if [[ -x "$PREFIX/bin/postgres" ]]; then
    "$PREFIX/bin/postgres" --version
    exit 0
fi

for tool in curl shasum tar make clang bison flex; do
    command -v "$tool" >/dev/null || {
        printf 'Missing build prerequisite: %s\n' "$tool" >&2
        exit 1
    }
done

for library in openssl@3 readline icu4c@78; do
    if [[ ! -d "/opt/homebrew/opt/$library" ]]; then
        printf 'Required native library is missing: %s\n' "$library" >&2
        exit 1
    fi
done

mkdir -p "$BUILD"
if [[ ! -f "$BUILD/$ARCHIVE" ]]; then
    # Bounded parallel ranges avoid the slow single-connection download on this Mac.
    CURL_ARGS=(--parallel --parallel-max 4)
    PARTS=()
    DOWNLOADS=0
    CHUNK_SIZE=$(((ARCHIVE_SIZE + 3) / 4))
    for INDEX in 0 1 2 3; do
        START=$((INDEX * CHUNK_SIZE))
        END=$((START + CHUNK_SIZE - 1))
        if [[ "$END" -ge "$ARCHIVE_SIZE" ]]; then
            END=$((ARCHIVE_SIZE - 1))
        fi
        PART="$BUILD/$ARCHIVE.part$INDEX"
        PARTS+=("$PART")
        if [[ -f "$PART.remaining" ]]; then
            cat "$PART.remaining" >>"$PART"
            rm -f "$PART.remaining"
        fi
        if [[ -f "$PART" ]]; then
            DOWNLOADED="$(wc -c <"$PART" | tr -d ' ')"
            START=$((START + DOWNLOADED))
        fi
        if [[ "$START" -gt $((END + 1)) ]]; then
            printf 'Invalid cached range size: %s\n' "$PART" >&2
            exit 1
        fi
        if [[ "$START" -eq $((END + 1)) ]]; then
            continue
        fi
        if [[ "$DOWNLOADS" -gt 0 ]]; then
            CURL_ARGS+=(--next)
        fi
        DOWNLOADS=$((DOWNLOADS + 1))
        CURL_ARGS+=(--fail --location --silent --show-error --retry 2
            --connect-timeout 30 --max-time 1800 --range "$START-$END"
            --output "$PART.remaining" "https://ftp.postgresql.org/pub/source/v$VERSION/$ARCHIVE")
    done
    if [[ "$DOWNLOADS" -gt 0 ]]; then
        printf 'Downloading official PostgreSQL source; checksum verification follows.\n'
        curl "${CURL_ARGS[@]}"
    fi
    for PART in "${PARTS[@]}"; do
        if [[ -f "$PART.remaining" ]]; then
            cat "$PART.remaining" >>"$PART"
            rm -f "$PART.remaining"
        fi
    done
    cat "${PARTS[@]}" >"$BUILD/$ARCHIVE.partial"
    printf '%s  %s\n' "$SHA256" "$BUILD/$ARCHIVE.partial" | shasum -a 256 -c -
    mv "$BUILD/$ARCHIVE.partial" "$BUILD/$ARCHIVE"
    rm -f "${PARTS[@]}"
fi
printf '%s  %s\n' "$SHA256" "$BUILD/$ARCHIVE" | shasum -a 256 -c -
tar -xjf "$BUILD/$ARCHIVE" -C "$BUILD"
cd "$BUILD/postgresql-$VERSION"

trap 'printf "Build failed. Log: %s\n" "$LOG" >&2; tail -n 60 "$LOG" >&2' ERR
printf 'Building PostgreSQL %s; log: %s\n' "$VERSION" "$LOG"
CPPFLAGS="-I/opt/homebrew/opt/openssl@3/include -I/opt/homebrew/opt/readline/include" \
LDFLAGS="-L/opt/homebrew/opt/openssl@3/lib -L/opt/homebrew/opt/readline/lib" \
ICU_CFLAGS="-I/opt/homebrew/opt/icu4c@78/include" \
ICU_LIBS="-L/opt/homebrew/opt/icu4c@78/lib -licui18n -licuuc -licudata" \
    ./configure --prefix="$PREFIX" --with-ssl=openssl --with-icu >"$LOG" 2>&1
make -j 4 >>"$LOG" 2>&1
make install >>"$LOG" 2>&1
"$PREFIX/bin/postgres" --version
