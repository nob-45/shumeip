#!/usr/bin/env bash
# 生成本地 HTTPS 证书（自签名 CA + 服务器证书），配合服务端的 --tls-cert / --tls-key。
#
#   bash scripts/make-cert.sh                # 输出到 ./certs
#   bash scripts/make-cert.sh /path/to/dir   # 自定义输出目录
#
# 为什么要 HTTPS：浏览器的 getUserMedia（「使用本机（电脑）摄像头」）只在安全上下文里
# 可用。用 http://<内网IP>:8080 访问时不是安全上下文，摄像头会被直接禁用。
#
# 生成的服务器证书覆盖 localhost、本机主机名和内网 IP；CA 有效期 10 年，
# 服务器证书 825 天（Chrome 对叶子证书的上限）。信任一次 certs/ca.crt，
# 以后 https://<内网IP>:8443 就是正常的安全上下文，不需要任何浏览器启动参数。
set -euo pipefail

OUT="${1:-certs}"
IP="$(hostname -I | awk '{print $1}')"
HOST="$(hostname)"
: "${IP:?没有检测到内网 IP，请确认已连上 Wi-Fi/网线}"

mkdir -p "$OUT"
cd "$OUT"

if [ -f ca.crt ] && [ -f ca.key ]; then
  echo "复用已有 CA：$OUT/ca.crt（删掉 ca.crt/ca.key 可重新生成）"
else
  openssl req -x509 -newkey rsa:2048 -sha256 -days 3650 -nodes \
    -keyout ca.key -out ca.crt \
    -subj "/CN=ZHK Local CA" \
    -addext "basicConstraints=critical,CA:TRUE,pathlen:0" \
    -addext "keyUsage=critical,keyCertSign,cRLSign"
  chmod 600 ca.key
fi

openssl req -newkey rsa:2048 -sha256 -nodes -keyout server.key -out server.csr \
  -subj "/CN=$HOST"

cat > san.cnf <<EOF
subjectAltName=DNS:localhost,DNS:$HOST,DNS:$HOST.local,IP:127.0.0.1,IP:$IP
extendedKeyUsage=serverAuth
keyUsage=critical,digitalSignature,keyEncipherment
EOF

openssl x509 -req -in server.csr -CA ca.crt -CAkey ca.key -CAcreateserial \
  -out server.crt -days 825 -sha256 -extfile san.cnf
rm -f server.csr san.cnf
chmod 600 server.key

echo
echo "已生成："
echo "  服务器证书  $OUT/server.crt   （SAN: localhost / $HOST / $IP）"
echo "  服务器私钥  $OUT/server.key"
echo "  根证书      $OUT/ca.crt       （导入到系统/浏览器的「受信任根证书」即可）"
echo
echo "启动："
echo "  python3 -m server --web-root dist --http-port 8443 \\"
echo "      --tls-cert $OUT/server.crt --tls-key $OUT/server.key"
echo
echo "然后打开 https://$IP:8443/ （首次会提示证书不受信任，信任 ca.crt 后消失）"
