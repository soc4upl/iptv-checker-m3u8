python3 -m pip install --user requests
sudo apt-get update && sudo apt-get install -y ffmpeg 

Самый безопасный для LB (меньше ложных timeout)

python3 checker.py \
  --playlist "url" \
  --mode seg \
  --workers 6 \
  --sleep 0.06 \
  --connect-timeout 3 \
  --read-timeout 14 \
  --retries 2 \
  --retry-sleep 0.9 \
  --out-prefix scan_v2
  
Быстрый (если LB выдерживает)

python3 iptv_check_v2.py \
  --playlist "" \
  --mode seg \
  --workers 12 \
  --sleep 0.02 \
  --read-timeout 10 \
  --retries 1 \
  --out-prefix scan_fast

Только “m3u8 живой” (очень лёгкая проверка)

python3 iptv_check_v2.py \
  --playlist "" \
  --mode m3u8 \
  --workers 16 \
  --sleep 0.01 \
  --read-timeout 8 \
  --retries 1 \
  --out-prefix scan_m3u8
