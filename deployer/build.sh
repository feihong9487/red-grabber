#!/usr/bin/env bash
set -e
cd "$(dirname "$0")"; ROOT=..
U() { cygpath -u "$1" 2>/dev/null || echo "$1"; }
CLI=${ARDUINO_CLI:-$(command -v arduino-cli || true)}
for c in "$(U "$USERPROFILE")/Arduino IDE" "$(U "$LOCALAPPDATA")/Programs/Arduino IDE" "$(U "$PROGRAMFILES")/Arduino IDE"; do
  [ -z "$CLI" ] && [ -x "$c/resources/app/lib/backend/resources/arduino-cli.exe" ] && CLI="$c/resources/app/lib/backend/resources/arduino-cli.exe"
done
BOSSAC=${BOSSAC:-$(U "$LOCALAPPDATA")/Arduino15/packages/arduino/tools/bossac/1.9.1-arduino5/bossac.exe}
[ -x "$CLI" ] || { echo "找不到 arduino-cli，請設定 ARDUINO_CLI"; exit 1; }
[ -f "$BOSSAC" ] || { echo "找不到 bossac，請先用 Arduino IDE 安裝 UNO R4 板子套件，或設定 BOSSAC"; exit 1; }
"$CLI" compile --fqbn arduino:renesas_uno:unor4wifi --output-dir $ROOT/build_r4 $ROOT/r4_red_grabber | grep -E "Sketch|error" || true
R4V=$(grep -oP '#define FW_VER "\K[^"]+' $ROOT/r4_red_grabber/r4_red_grabber.ino)
CAMV=$(grep -oP '^FW_VER = "\K[^"]+' $ROOT/openmv/main.py)
APPV=${APPV:-$R4V}
python -m py_compile $ROOT/openmv/main.py && rm -rf $ROOT/openmv/__pycache__
rm -rf payload; mkdir -p payload/{firmware,tools,camera,dashboard}
cp $ROOT/build_r4/r4_red_grabber.ino.bin payload/firmware/r4_red_grabber.bin
cp "$BOSSAC" payload/tools/
cp $ROOT/openmv/main.py payload/camera/
cp $ROOT/dashboard/index.html payload/dashboard/
printf '{"app":"%s","r4":"%s","cam":"%s"}\n' "$APPV" "$R4V" "$CAMV" > payload/manifest.json
cat payload/manifest.json
pyinstaller --noconfirm --onefile --windowed --name RedGrabberSetup --icon icon.ico --add-data "payload;payload" app.py 2>&1 | grep -E "ERROR|EXE-00.toc completed" | tail -1
mkdir -p $ROOT/release && cp dist/RedGrabberSetup.exe $ROOT/release/
ls -la $ROOT/release/RedGrabberSetup.exe
