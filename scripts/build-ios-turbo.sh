#!/bin/sh
# The Turbo model's library for the iPhone app (shell/ios/turbo/CMakeLists.txt):
# whisper.cpp with the app's patches on Metal and shell/native, for the phone and for
# the simulator, as shell/ios/App/Turbo/IvritTurbo.xcframework (not in git), which
# the app links and Swift imports as IvritTurbo (recording.h, stablets.h).
# build-ios.sh runs this. Needs Xcode and CMake.
set -eu
cd "$(dirname "$0")/.."
scripts/fetch-whisper.sh whisper
out=$(pwd)/build/ios-turbo
framework=shell/ios/App/Turbo/IvritTurbo.xcframework
jobs=$(sysctl -n hw.ncpu 2>/dev/null || echo 4)

# build <sdk>: one static library of everything, libivritturbo.a, in $out/<sdk>.
build() {
  sdk=$1
  sysroot=$(xcrun --sdk "$sdk" --show-sdk-path)
  cmake -S shell/ios/turbo -B "$out/$sdk/cmake" -G "Unix Makefiles" \
    -DCMAKE_BUILD_TYPE=Release -DCMAKE_SYSTEM_NAME=iOS -DCMAKE_OSX_SYSROOT="$sdk" \
    -DCMAKE_OSX_ARCHITECTURES=arm64 -DCMAKE_OSX_DEPLOYMENT_TARGET=16.0 \
    -DZLIB_INCLUDE_DIR="$sysroot/usr/include" -DZLIB_LIBRARY="$sysroot/usr/lib/libz.tbd" >/dev/null
  cmake --build "$out/$sdk/cmake" -j "$jobs"
  # ivritnative and whatever it links (whisper, ggml and its backends), as one.
  find "$out/$sdk/cmake" -name '*.a' > "$out/$sdk/libs.txt"
  rm -f "$out/$sdk/libivritturbo.a"
  # shellcheck disable=SC2046
  libtool -static -no_warning_for_no_symbols -o "$out/$sdk/libivritturbo.a" $(cat "$out/$sdk/libs.txt")
}

build iphoneos
build iphonesimulator

headers=$out/include
rm -rf "$headers"
mkdir -p "$headers"
cp shell/native/recording/recording.h shell/native/stablets/stablets.h "$headers/"
cat > "$headers/module.modulemap" <<'MAP'
module IvritTurbo {
    header "recording.h"
    header "stablets.h"
    link "c++"
    link "z"
    link framework "Metal"
    link framework "Foundation"
    link framework "Accelerate"
    export *
}
MAP

rm -rf "$framework"
mkdir -p "$(dirname "$framework")"
xcodebuild -create-xcframework \
  -library "$out/iphoneos/libivritturbo.a" -headers "$headers" \
  -library "$out/iphonesimulator/libivritturbo.a" -headers "$headers" \
  -output "$framework"
echo "built $framework"
