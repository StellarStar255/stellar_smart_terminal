#!/usr/bin/env bash
# Local test build using the stock Android SDK and JDK 17.
set -euo pipefail
cd "$(dirname "$0")"
: "${ANDROID_HOME:?Set ANDROID_HOME to your Android SDK}"
sdk="$ANDROID_HOME/platforms/android-35/android.jar"
export PATH="$ANDROID_HOME/build-tools/35.0.1:$PATH"
cache="${XDG_CACHE_HOME:-$HOME/.cache}/stellar-terminal-android"
mkdir -p "$cache" build
out=$(mktemp -d "$PWD/build/run.XXXXXXXX")
mkdir -p "$out"/{classes,res/drawable-nodpi,dex}
trap 'rm -rf "$out"' EXIT
libs=()
fetch() {
    local file="$cache/${1##*/}.jar"
    if [[ ! -f "$file" ]]; then
        curl -fsSL "https://repo.maven.apache.org/maven2/$1.jar" -o "$out/download"
        mv "$out/download" "$file"
    fi
    echo "$2  $file" | shasum -a 256 -c -
    libs+=("$file")
}
fetch com/squareup/okhttp3/okhttp/3.14.9/okhttp-3.14.9 2570fab55515cbf881d7a4ceef49fc515490bc027057e666776a2832465aeca0
fetch com/squareup/okio/okio/1.17.2/okio-1.17.2 f80ce42d2ffac47ad4c47e1d6f980d604d247ceb1a886705cf4581ab0c9fe2b8
fetch com/google/zxing/core/3.5.3/core-3.5.3 8d8064c1636fdaef7189dd9055c7d59950a8940a12f2293956446ec3c109fd82
cp ../ios/TerminalPhone/Assets.xcassets/AppIcon.appiconset/AppIcon.png "$out/res/drawable-nodpi/stellar.png"
cp -R res/values "$out/res/"
aapt2 compile --dir "$out/res" -o "$out/res.zip"
manifest=AndroidManifest.xml
sources=(src/*.java)
apk=build/Stellar-Terminal-Android.apk
if [[ ${1:-} == --test ]]; then
    manifest=tests/AndroidManifest.xml
    sources+=(tests/Checks.java)
    apk=build/Checks.apk
fi
aapt2 link -I "$sdk" --manifest "$manifest" --version-code 1 --version-name 0.1.0 -o "$out/raw.apk" "$out/res.zip"
cp=$(IFS=:; echo "${libs[*]}")
javac -encoding UTF-8 -source 8 -target 8 -bootclasspath "$sdk:$ANDROID_HOME/build-tools/35.0.1/core-lambda-stubs.jar" -cp "$cp" -d "$out/classes" "${sources[@]}"
jar cf "$out/app.jar" -C "$out/classes" .
d8 --min-api 26 --lib "$sdk" --output "$out/dex" "$out/app.jar" "${libs[@]}"
(cd "$out/dex" && zip -q ../raw.apk classes*.dex)
zipalign -f 4 "$out/raw.apk" "$out/aligned.apk"
key="$HOME/.android/stellar-debug.jks"
if [[ ! -e "$key" ]]; then
    mkdir -p "$HOME/.android"
    (umask 077; keytool -genkeypair -keystore "$key" -alias androiddebugkey -storepass android -keypass android \
        -keyalg RSA -keysize 2048 -validity 3650 -dname "CN=Android Debug")
fi
apksigner sign --ks "$key" --ks-pass pass:android --out "$apk" "$out/aligned.apk"
apksigner verify --verbose "$apk"
shasum -a 256 "$apk"
