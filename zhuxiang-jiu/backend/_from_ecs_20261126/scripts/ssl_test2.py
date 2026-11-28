import ssl, http.client
try:
    import certifi
    has = certifi.where()
except ImportError:
    has = None
print('certifi:', has or 'MISSING')
tests = [('default', ssl.create_default_context())]
if has:
    tests.append(('certifi', ssl.create_default_context(cafile=has)))
tests.append(('noverify', ssl._create_unverified_context()))
for name, ctx in tests:
    try:
        c = http.client.HTTPSConnection('open.bigmodel.cn', 443, timeout=8, context=ctx)
        c.request('GET', '/')
        r = c.getresponse()
        print(name, '->', r.status)
        c.close()
    except Exception as e:
        print(name, '-> ERR', type(e).__name__, str(e)[:70])