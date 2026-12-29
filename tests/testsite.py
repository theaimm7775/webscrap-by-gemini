"""A small local website (and a forwarding proxy) used by the engine and UI tests."""
import http.server
import socketserver
import threading
import time
import urllib.request

PARA = ('The river town kept its records in a tin box under the post office counter, and every evening the clerk '
        'copied the day into a ledger so that nothing about the water levels, the ferry times or the market prices '
        'would be lost when the monsoon came back. ')


def article(n):
    body = ''.join(f'<p>Story {n}, part {i}. {PARA}Entry number {n * 100 + i} closes the note.</p>' for i in range(1, 7))
    return f'''<!doctype html><html lang="en"><head><title>Story {n} of the river town</title>
<meta name="author" content="Asha Writer"><meta property="article:published_time" content="2026-03-0{(n % 9) + 1}"></head>
<body><nav><a href="/">Home</a></nav><article><h1>Story {n} of the river town</h1><div class="entry-content">{body}
<h2>Levels</h2><table><tr><th>Day</th><th>Metres</th></tr><tr><td>Mon</td><td>2.{n}</td></tr></table></div></article>
<footer>contact: clerk{n}@example.org</footer></body></html>'''


def listing(page):
    ids = range(1, 5) if page == 1 else range(5, 8)
    links = ''.join(f'<article class="post"><h2><a href="/story/{i}">Story {i} of the river town</a></h2></article>' for i in ids)
    nxt = '<a class="next" rel="next" href="/list?page=2">Next</a>' if page == 1 else ''
    return f'<!doctype html><html><head><title>Stories</title></head><body><main>{links}{nxt}</main></body></html>'


CHALLENGE = ('<!doctype html><html><head><title>Just a moment...</title></head><body>'
             '<div id="challenge-running">Checking your browser before accessing the site.</div>'
             '<script>window._cf_chl_opt={};</script></body></html>')


MANY_PAGES, PER_PAGE = 12, 4


def many(page):
    """One page of a long list: /many?page=1 ... /many?page=12, four stories on each."""
    first = (page - 1) * PER_PAGE
    links = ''.join(f'<article class="post"><h2><a href="/ls/{100 + first + i}">Long list story number {first + i}</a></h2></article>'
                    for i in range(PER_PAGE))
    nxt = f'<a class="next" rel="next" href="/many?page={page + 1}">Next</a>' if page < MANY_PAGES else ''
    return f'<!doctype html><html><head><title>Long list</title></head><body><main>{links}{nxt}</main></body></html>'


def cards(page):
    """A list built from plain boxes: no headings, only numbered pages, and links in a side bar."""
    boxes = ''.join(f'<div class="box"><a href="/tale/the-ferry-and-the-ledger-{page}{i}">The ferry and the ledger, tale {page}{i}</a>'
                    f'<span>river town</span></div>' for i in range(1, 6))
    numbers = ''.join(f'<li class="active"><span>{n}</span></li>' if n == page else f'<li><a href="/cards?page={n}">{n}</a></li>' for n in (1, 2, 3))
    side = ''.join(f'<li><a href="/tale/popular-old-favourite-{i}">Popular favourite {i}</a></li>' for i in range(3))
    return (f'<!doctype html><html><head><title>Tales</title></head><body><div class="grid">{boxes}</div>'
            f'<ul class="pagination">{numbers}</ul><div class="sidebar"><ul>{side}</ul></div></body></html>')


def excerpts(page):
    """A blog front page: long excerpts, and a next button that shows only an icon."""
    posts = ''.join(f'<div class="post"><h2><a href="/tale/a-long-winter-{page}{i}">A long winter {page}{i}</a></h2>'
                    f'<p>{PARA * 2}</p></div>' for i in range(1, 5))
    nxt = f'<a class="next page-numbers" href="/excerpts/{page + 1}"><i class="icon"></i></a>' if page < 3 else ''
    return f'<!doctype html><html><head><title>Winter blog</title></head><body><main>{posts}{nxt}</main></body></html>'


class Handler(http.server.BaseHTTPRequestHandler):
    hits = []
    unlocked = False   # the person has passed the check of /gate/
    bounced = set()    # /bounce/ addresses that were sent away once
    active = peak = 0  # requests being answered at the same time
    count_lock = threading.Lock()

    def slowly(self, seconds, body):
        with Handler.count_lock:
            Handler.active += 1
            Handler.peak = max(Handler.peak, Handler.active)
        time.sleep(seconds)
        with Handler.count_lock:
            Handler.active -= 1
        try:
            self.send(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def log_message(self, *a):
        pass

    def send(self, body, ctype='text/html; charset=utf-8', code=200, extra=()):
        data = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(data)))
        for k, v in extra:
            self.send_header(k, v)
        self.end_headers()
        if self.command != 'HEAD':
            self.wfile.write(data)

    def do_HEAD(self):
        self.do_GET()

    def do_GET(self):
        Handler.hits.append(self.path)
        path = self.path.split('?')[0]
        base = f'http://127.0.0.1:{self.server.server_address[1]}'
        if path == '/':
            return self.send(extra=[('Set-Cookie', 'visit=1; Path=/; Max-Age=3600')], body=f'''<!doctype html><html><head><title>River Town Archive</title><link rel="stylesheet" href="/site.css"></head>
<body><h1>River Town Archive</h1><p>{PARA * 3}</p>
<a href="/list">Stories</a> <a href="/story/1">First</a> <a href="/story/2">Second</a> <a href="/files/report.pdf">Report</a>
<a href="/private/secret">Secret</a> <a href="/moved">Moved</a> <img src="/pic.png"></body></html>''')
        visited = 'visit=1' in (self.headers.get('Cookie') or '')
        if path.startswith('/warm/'):  # refuses anyone who did not arrive through the homepage
            return self.send(article(1)) if visited else self.send('come in through the front door', code=403)
        if path.startswith('/guarded/'):  # also refuses plain HTTP clients: only browsers send Sec-Fetch-Mode
            ok = visited and self.headers.get('Sec-Fetch-Mode')
            return self.send(article(2)) if ok else self.send(CHALLENGE, code=403)
        if path.startswith('/locked/'):  # only a person gets past this one
            return self.send(CHALLENGE, code=403)
        if path == '/cards':
            number = int(self.path.partition('page=')[2] or 1)
            return self.send(cards(number)) if number <= 3 else self.send('not found', code=404)
        if path.startswith('/excerpts'):
            number = int(path[10:] or 1)
            return self.send(excerpts(number)) if number <= 3 else self.send('not found', code=404)
        if path.startswith('/tale/'):
            number = sum(map(ord, path)) % 97 + int(path.rsplit('-', 1)[1])
            return self.send(article(number).replace('<h1>Story', f'<h1>{path.rsplit("/", 1)[1]} story'))
        if path.startswith('/quick/'):
            return self.slowly(0.3, article(int(path[7:])))
        if path == '/many':
            page = int(self.path.partition('page=')[2] or 1)
            return self.slowly(0.4, many(page)) if page <= MANY_PAGES else self.send('not found', code=404)
        if path.startswith('/ls/'):
            return self.slowly(0.4, article(int(path[4:])))
        if path.startswith('/hang/'):
            return self.slowly(15, article(1))
        if path.startswith('/gate/'):
            return self.send(article(int(path[6:]))) if Handler.unlocked else self.send(CHALLENGE, code=403)
        if path.startswith('/bounce/'):  # sends a visitor to a page robots.txt forbids, once or (/bounce/always) every time
            if path == '/bounce/always' or path not in Handler.bounced:
                Handler.bounced.add(path)
                return self.send('', code=302, extra=[('Location', '/private/wait')])
            return self.send(article(4))
        if path == '/robots.txt':
            return self.send(f'User-agent: *\nDisallow: /private/\nSitemap: {base}/sitemap.xml\n', 'text/plain')
        if path == '/sitemap.xml':
            urls = ''.join(f'<url><loc>{base}/story/{i}</loc></url>' for i in range(1, 8))
            return self.send(f'<?xml version="1.0"?><urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{urls}</urlset>', 'application/xml')
        if path.startswith('/story/') and path[7:].isdigit() and 1 <= int(path[7:]) <= 7:
            return self.send(article(int(path[7:])))
        if path == '/list':
            return self.send(listing(2 if 'page=2' in self.path else 1))
        if path == '/moved':
            return self.send('', code=302, extra=[('Location', '/story/3')])
        if path == '/files/report.pdf':
            return self.send(b'%PDF-1.4\n% tiny test file\n%%EOF\n', 'application/pdf')
        if path == '/site.css':
            return self.send('body{background:url(/pic.png)}', 'text/css')
        if path == '/pic.png':
            return self.send(bytes.fromhex('89504e470d0a1a0a0000000d4948445200000001000000010806000000'
                                           '1f15c4890000000d49444154789c626001000000ffff03000006000557bfabd40000000049454e44ae426082'), 'image/png')
        if path == '/app':
            return self.send('''<!doctype html><html><head><title>Script page</title></head><body><div id="root"></div>
<script>document.getElementById('root').innerHTML='<article><h1>Built by script</h1><p>'+'This sentence only exists after JavaScript runs in a real browser engine. '.repeat(12)+'</p></article>';</script></body></html>''')
        if path == '/private/secret':
            return self.send('<html><body>robots should keep us out</body></html>')
        return self.send('not found', code=404)


class ProxyHandler(http.server.BaseHTTPRequestHandler):
    """Plain HTTP forward proxy that records what went through it."""
    seen = []

    def log_message(self, *a):
        pass

    def do_GET(self):
        ProxyHandler.seen.append(self.path)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        try:
            with opener.open(self.path, timeout=10) as r:
                data, code, ctype = r.read(), r.status, r.headers.get('Content-Type', 'text/html')
        except urllib.error.HTTPError as e:
            data, code, ctype = e.read(), e.code, e.headers.get('Content-Type', 'text/plain')
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)


class _Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True
    request_queue_size = 512


def serve(handler=Handler, port=0):
    srv = _Server(('127.0.0.1', port), handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, f'http://127.0.0.1:{srv.server_address[1]}'
