import ssl
try:
    import certifi
    print('certifi:', certifi.where())
except ImportError:
    print('certifi: MISSING')
for name, ctx in [
    ('default', ssl.create_default_context()),
    ('noverify', ssl._create_unverified_context()),
]:
    try:
        import certifi
        if name == 'certifi':
            ctx = ssl.create_default_context(cafile=certifi.where())
    except Exception:
        pass
    import http.client
    try:
        c = http.client.HTTPSConnection('open.bigmodel.cn', 443, timeout=10, context=ctx)
        c.request('GET', '/')
        r = c.getresponse()
        print(name, '->', r.status)
        c.close()
    except Exception as e:
        print(name, '-> ERR', type(e).__name__, str(e)[:80])