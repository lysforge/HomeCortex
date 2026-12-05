#!/usr/bin/env bash
# Deploy homecortex-oh2p onto a rooted Xiaomi Smart Speaker Pro (OH2P, firmware 1.62.2)
# Usage: ./install-oh2p.sh <ssh-target> <wss-realtime-url> [device-mac]
# Example: ./install-oh2p.sh root@192.168.1.100 wss://your-domain.example.com/realtime/v1/<TOKEN>
set -euo pipefail

if [ $# -lt 2 ]; then
  echo "Usage: $0 <ssh-target> <wss-realtime-url> [device-id]" >&2
  exit 1
fi

SSH_TARGET="$1"
WSS_URL="$2"
DEVICE_ID="${3:-02:00:00:00:00:01}"

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
OH2P_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
BIN="$OH2P_DIR/target/armv7-unknown-linux-gnueabihf/release/homecortex-oh2p"

if [ ! -x "$BIN" ]; then
  echo "Missing compiled binary: $BIN" >&2
  echo "Run ./scripts/build-armv7.sh first." >&2
  exit 1
fi

# Generate clean 44-byte-header 50ms silence WAV (zero LIST/INFO metadata so mipns never pops!)
TMP_WAV="$(mktemp /tmp/homecortex-silence.XXXXXX.wav)"
trap 'rm -f "$TMP_WAV"' EXIT
python3 - "$TMP_WAV" << 'PY'
import sys, wave
with wave.open(sys.argv[1], "wb") as wf:
    wf.setnchannels(1)
    wf.setsampwidth(2)
    wf.setframerate(16000)
    wf.writeframes(b"\x00" * (16000 * 2 // 20))
PY

echo "[install] Preparing /data/homecortex on $SSH_TARGET ..."
ssh "$SSH_TARGET" 'mkdir -p /data/homecortex /data/sound_custom /data/mipns'

echo "[install] Uploading homecortex-oh2p binary ..."
cat "$BIN" | ssh "$SSH_TARGET" 'cat > /data/homecortex/homecortex-oh2p.new && chmod +x /data/homecortex/homecortex-oh2p.new && mv /data/homecortex/homecortex-oh2p.new /data/homecortex/homecortex-oh2p'

echo "[install] Uploading launcher, boot hook, and clean silence WAV ..."
cat "$SCRIPT_DIR/start-agent.sh" | ssh "$SSH_TARGET" 'cat > /data/homecortex/start-agent.sh && chmod +x /data/homecortex/start-agent.sh'
cat "$SCRIPT_DIR/init.sh" | ssh "$SSH_TARGET" 'cat > /data/init.sh && chmod +x /data/init.sh'
cat "$TMP_WAV" | ssh "$SSH_TARGET" 'cat > /data/sound_custom/_silence.wav'

printf '%s\n' "$WSS_URL" | ssh "$SSH_TARGET" 'cat > /data/homecortex/server.txt && chmod 600 /data/homecortex/server.txt'
printf '%s\n' "$DEVICE_ID" | ssh "$SSH_TARGET" 'cat > /data/homecortex/device_id.txt'

echo "[install] Enabling native no_wakeup_tone and starting HomeCortex takeover ..."
ssh "$SSH_TARGET" '
touch /data/mipns/no_wakeup_tone
if [ ! -L /data/sound ] && [ -d /usr/share/sound-vendor/AiNiRobot ]; then
  cp -a /usr/share/sound-vendor/AiNiRobot/* /data/sound_custom/ 2>/dev/null || true
  ln -sfn /data/sound_custom /data/sound
fi
for f in wakeup_ei_01.wav wakeup_ei_02.wav wakeup_wozai.wav wakeup_zai_01.wav wakeup_zai_02.wav; do
  cp -f /data/sound_custom/_silence.wav "/data/sound_custom/$f" 2>/dev/null || true
done
/data/homecortex/start-agent.sh restart
/data/homecortex/start-agent.sh status
'
echo "[install] Completed cleanly!"
