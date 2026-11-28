#!/bin/bash
set -e
AKID="${ALIYUN_AK_ID:?export ALIYUN_AK_ID first}"
SECRET="${ALIYUN_AK_SECRET:?export ALIYUN_AK_SECRET first}"
HOST=https://zxjiu-videos.oss-cn-hangzhou.aliyuncs.com
EP=$HOST/deploy/ecs8147
KEY=deploy/ecs8147/key.pem
# OBJ is the V4 CanonicalResource, so it carries the bucket. The URL printed at
# the end must NOT: HOST is already virtual-hosted style (bucket as subdomain),
# so HOST + OBJ would repeat the bucket and 404. Signature and URL therefore
# take two different path forms -- do not unify them.
OBJ=/zxjiu-videos/$KEY
PUTOBJ=/zxjiu-videos/deploy/ecs8147/install-ecs.ps1
REGION=cn-hangzhou
# V4 caps x-oss-expires at 7 days, so 86400 stays legal. Deliberately NOT
# shortened: install-ecs.ps1 is fetched by the ECS box hours later, and a
# shorter TTL is not what makes this safe -- the private ACL on the PUT below
# is. Lower it only if that fetch window is ever tightened.
TTL=86400

# --- presigned GET URL for key.pem -----------------------------------------
# This bucket FORBIDS V1 query signatures (403 AccessDenied "V1 url signature
# is forbidden.", EC 0002-00000079), so the previous
# ?OSSAccessKeyId=&Expires=&Signature= URL was a dead link: it was baked into
# install-ecs.ps1 and the ECS-side download could only ever fail. V4 presigned
# is the only form that works here. V1 *header* auth is unaffected, so the PUT
# further down stays V1.
#
# CanonicalRequest is SIX segments: METHOD / "/{bucket}/{key}" / sorted
# canonical query / canonical headers / additional headers / UNSIGNED-PAYLOAD.
# $OBJ already is "/{bucket}/{key}". No header is signed, so the two middle
# segments are empty and THREE newlines sit before UNSIGNED-PAYLOAD -- do not
# tidy that away. x-oss-signature itself never enters the canonical query. Key
# segments are UriEncoded but '/' is not; the credential value is fully encoded,
# '/' included.
#
# python3 does the signing rather than openssl: V4 needs a BINARY intermediate
# key, `openssl dgst -hmac` only accepts a string key, and the `-mac HMAC
# -macopt hexkey:` spelling behaves differently across openssl 1.x/3.x. python3
# is already a hard dependency of this script (it patches install-ecs.ps1
# below) and its stdlib hmac has no such ambiguity. Quoted heredoc => no shell
# expansion inside, and the URL is never echoed to stdout.
URL=$(python3 - "$AKID" "$SECRET" "$REGION" "$HOST" "$OBJ" "$KEY" "$TTL" << 'PYEOF'
import hashlib, hmac, sys
from datetime import datetime, timezone
from urllib.parse import quote

akid, secret, region, host, obj, key, ttl = sys.argv[1:8]
now = datetime.now(timezone.utc)
ds = now.strftime('%Y%m%d')
dts = now.strftime('%Y%m%dT%H%M%SZ')
path = quote(obj, safe='/')         # canonical resource: /{bucket}/{key}
upath = '/' + quote(key, safe='/')  # URL path: /{key}, bucket lives in HOST

cq = '&'.join(sorted([
    'x-oss-credential=' + quote(
        '%s/%s/%s/oss/aliyun_v4_request' % (akid, ds, region), safe=''),
    'x-oss-date=' + dts,
    'x-oss-expires=' + ttl,
    'x-oss-signature-version=OSS4-HMAC-SHA256',
]))
cr = 'GET\n%s\n%s\n\n\nUNSIGNED-PAYLOAD' % (path, cq)
cr_hash = hashlib.sha256(cr.encode('utf-8')).hexdigest()
sts = 'OSS4-HMAC-SHA256\n%s\n%s/%s/oss/aliyun_v4_request\n%s' % (
    dts, ds, region, cr_hash)


def h(key, msg):
    return hmac.new(key, msg.encode('utf-8'), hashlib.sha256).digest()


k = h(('aliyun_v4' + secret).encode('utf-8'), ds)
k = h(k, region)
k = h(k, 'oss')
k = h(k, 'aliyun_v4_request')
sig = hmac.new(k, sts.encode('utf-8'), hashlib.sha256).hexdigest()
print('%s%s?%s&x-oss-signature=%s' % (host, upath, cq, sig))
PYEOF
)

python3 - "$URL" << 'PYEOF'
import sys, re
url = sys.argv[1]
p = '/tmp/ecs_bundle/install-ecs.ps1'
s = open(p, encoding='utf-8').read()
s2 = re.sub(r"Invoke-WebRequest 'https://[^']+key\.pem[^']*'", "Invoke-WebRequest '%s'" % url, s)
assert s2 != s, 'placeholder not found'
open(p, 'w', encoding='utf-8').write(s2)
print('install-ecs.ps1 patched')
PYEOF

# 回传 OSS
# The ACL header is mandatory, not cosmetic: the bucket itself is public-read
# (GET /?acl => <Grant>public-read</Grant>; ?policy => NoSuchBucketPolicy), so
# merely OMITTING x-oss-object-acl leaves install-ecs.ps1 -- which embeds a
# working key.pem download URL -- world-readable. That was the real exposure.
# Signing rule: the header appears in the string-to-sign with NO space after
# the colon and on the wire WITH one. Do not "tidy" them to match; that yields
# 403 SignatureDoesNotMatch.
DATE=$(date -u '+%a, %d %b %Y %H:%M:%S GMT')
PSIG=$(printf 'PUT\n\ntext/plain\n%s\nx-oss-object-acl:private\n%s' "$DATE" "$PUTOBJ" \
  | openssl dgst -sha1 -hmac "$SECRET" -binary | base64)
# `|| true` because set -e would otherwise abort on a connect failure before
# the FAIL line below says anything; curl still prints 000 for %{http_code}.
PUTCODE=$(curl -sS --connect-timeout 15 -o /dev/null -w '%{http_code}' -X PUT \
  -H "Date: $DATE" -H "Content-Type: text/plain" \
  -H "Authorization: OSS $AKID:$PSIG" -H "x-oss-object-acl: private" \
  --data-binary @/tmp/ecs_bundle/install-ecs.ps1 \
  "$EP/install-ecs.ps1" || true)
if [ "$PUTCODE" != "200" ]; then
  echo "FAIL put-install http=$PUTCODE"
  exit 1
fi
echo "install re-uploaded acl=private"

# 验证 presigned
# A presigned URL can only be proved with GET (HEAD always 403s). -r 0-0 keeps
# the key material out of the body; OSS answers 206, and 200 is accepted too
# since either proves the signature was validated. The URL itself is never
# printed -- it carries a live signature -- only its length is.
GETCODE=$(curl -sS --connect-timeout 15 -o /dev/null -w '%{http_code}' -r 0-0 "$URL" || true)
if [ "$GETCODE" != "206" ] && [ "$GETCODE" != "200" ]; then
  echo "FAIL presigned-get http=$GETCODE"
  exit 1
fi
echo "presigned GET ok http=$GETCODE ttl=${TTL}s urlChars=${#URL}"
