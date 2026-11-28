import ssl, http.client, socket, time
ips = socket.getaddrinfo('open.bigmodel.cn', 443, socket.AF_INET)
uniq = sorted({i[4][0] for i in ips})
print('DNS IPs:', uniq)
ok = fail = 0
for i in range(10):
    try:
        c = http.client.HTTPSConnection('open.bigmodel.cn', 443, timeout=8)
        c.request('GET', '/')
        r = c.getresponse()
        ok += 1
        c.close()
    except Exception as e:
        fail += 1
        print(i, 'ERR', type(e).__name__, str(e)[:60])
    time.sleep(0.4)
print(f'loop: ok={ok} fail={fail}')