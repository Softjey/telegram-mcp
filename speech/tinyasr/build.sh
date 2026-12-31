#!/bin/sh
# Build tinyasr-cli and download its models into the directory given as $1.
set -eu
OUT=$1
HERE=$(cd "$(dirname "$0")" && pwd)
SRC=${TINYASR_SRC:-$(mktemp -d)/tinyasr}
REPO=https://github.com/dkaraush/tinyasr.git
COMMIT=c2e03f26442ab2e4b9e14c3919a85eede2f86d84
MODELS=${TINYASR_MODELS:-en-ru-uk}

if [ ! -d "$SRC/.git" ]; then
    # Sources only: the repository also carries more than 1 GB of language models.
    git clone -q --depth 1 --filter=blob:none --no-checkout "$REPO" "$SRC"
    git -C "$SRC" sparse-checkout set --no-cone /src/ /include/ /Cargo.toml /LICENSE
    git -C "$SRC" fetch -q --depth 1 --filter=blob:none origin "$COMMIT"
    git -C "$SRC" checkout -q "$COMMIT"
fi
(cd "$SRC" && cargo build --release --features c-api)
mkdir -p "$OUT"
cc -O2 -I "$SRC/include" "$HERE/cli.c" "$SRC/target/release/libtinyasr.a" \
    -lpthread -lm ${TINYASR_LDLIBS:-} -o "$OUT/tinyasr-cli"
for name in "$MODELS.tzf" silero_vad.onnx tinylid.bin; do
    [ -f "$OUT/$name" ] || curl -fsSL \
        "https://raw.githubusercontent.com/dkaraush/tinyasr/$COMMIT/models/$name.gz" \
        | gunzip > "$OUT/$name"
done
