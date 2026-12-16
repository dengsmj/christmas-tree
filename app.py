#!/usr/bin/env python3
"""Christmas-tree server: static files + share links + health.

- GET  /                -> index.html
- GET  /assets/...      -> gesture engine assets
- GET  /health          -> JSON health (watchdog)
- POST /api/share       -> store customization payload, return {id, url}
- GET  /s/<id>          -> index.html with the payload injected (read-only)
- GET  /api/replies/<id>  -> guestbook replies for a share
- POST /api/replies/<id>  -> add a reply {name, text, photo?} to a share
"""
import html as html_lib
import json
import mimetypes
import os
import re
import secrets
import threading
import time
from collections import defaultdict, deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import unquote, urlparse

ROOT = os.path.dirname(os.path.abspath(__file__))
SHARES = os.path.join(ROOT, "shares")
PORT = int(os.environ.get("PORT", "29928"))
MAX_BODY = 30 * 1024 * 1024
START = time.time()
os.makedirs(SHARES, exist_ok=True)

# Only these paths are public. Everything else (app.py, start.sh, logs,
# shares/, repo files) stays private.
PUBLIC_FILES = {"/index.html", "/og.jpg"}
PUBLIC_PREFIXES = ("/assets/",)

# Basic abuse guards: 30 shares/hour/IP, 10 replies/hour/IP.
RATE_WINDOW = 3600
_rate_lock = threading.Lock()
_rate_hits = defaultdict(deque)


def rate_limited(ip, bucket="share", limit=30):
    now = time.time()
    with _rate_lock:
        hits = _rate_hits[(bucket, ip)]
        while hits and hits[0] <= now - RATE_WINDOW:
            hits.popleft()
        if len(hits) >= limit:
            return True
        hits.append(now)
        return False

INDEX = open(os.path.join(ROOT, "index.html"), "rb").read()
ID_RE = re.compile(r"^[A-Za-z0-9_-]{6,24}$")

STATS = os.path.join(ROOT, "stats")
os.makedirs(STATS, exist_ok=True)
REPLIES = os.path.join(ROOT, "replies")
os.makedirs(REPLIES, exist_ok=True)
MAX_REPLIES_PER_SHARE = 50
MAX_REPLY_PHOTO_CHARS = 2_400_000  # ~1.8MB binary as base64
_file_lock = threading.Lock()


def now_cn():
    import datetime
    return datetime.datetime.now(
        datetime.timezone(datetime.timedelta(hours=8))).isoformat(timespec="seconds")


def bump_stat(sid, event, ip="", ua=""):
    import hashlib
    f = os.path.join(STATS, sid + ".json")
    with _file_lock:
        try:
            d = json.load(open(f, encoding="utf-8"))
        except Exception:
            d = {"views": 0, "visitors": [], "gesture": 0, "replies": 0,
                 "first": None, "last": None}
        d.setdefault("replies", 0)
        now = now_cn()
        if event == "view":
            d["views"] += 1
            h = hashlib.sha256((ip + "|" + ua + "|" + now[:10]).encode()).hexdigest()[:12]
            if h not in d["visitors"]:
                d["visitors"].append(h)
        elif event == "gesture":
            d["gesture"] += 1
        elif event == "reply":
            d["replies"] += 1
        d["first"] = d["first"] or now
        d["last"] = now
        json.dump(d, open(f, "w", encoding="utf-8"), ensure_ascii=False)
        return d


def load_replies(sid):
    f = os.path.join(REPLIES, sid + ".json")
    try:
        d = json.load(open(f, encoding="utf-8"))
        return d if isinstance(d, list) else []
    except Exception:
        return []


def add_reply(sid, name, text, photo):
    with _file_lock:
        replies = load_replies(sid)
        if len(replies) >= MAX_REPLIES_PER_SHARE:
            return None
        entry = {"name": name, "text": text, "ts": now_cn()}
        if photo:
            entry["photo"] = photo
        replies.append(entry)
        f = os.path.join(REPLIES, sid + ".json")
        json.dump(replies, open(f, "w", encoding="utf-8"), ensure_ascii=False)
        return entry


def safe_json(payload):
    return (
        json.dumps(payload, ensure_ascii=False)
        .replace("<", "\\u003c")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


REPLY_WIDGET = """
<button id="xmas-reply-btn" type="button" style="position:fixed;left:12px;bottom:12px;z-index:9999;background:rgba(20,30,20,.72);color:#ffe9a8;padding:8px 14px;border:1px solid rgba(255,233,168,.35);border-radius:999px;font-size:13px;backdrop-filter:blur(6px);cursor:pointer;">💌 回一句祝福</button>
<div id="xmas-reply-panel" style="display:none;position:fixed;left:0;right:0;bottom:0;z-index:10000;background:rgba(12,22,14,.94);color:#f5edd8;border-top:1px solid rgba(255,233,168,.3);border-radius:18px 18px 0 0;padding:16px 16px 22px;max-height:78vh;overflow:auto;font-family:system-ui,-apple-system,'PingFang SC','Microsoft YaHei',sans-serif;">
  <div style="max-width:480px;margin:0 auto;">
    <div style="display:flex;justify-content:space-between;align-items:center;">
      <div style="font-size:16px;font-weight:600;">给这棵树留句话 🎄</div>
      <button id="xmas-reply-close" type="button" style="background:none;border:none;color:#ffe9a8;font-size:20px;cursor:pointer;">✕</button>
    </div>
    <input id="xmas-reply-name" maxlength="30" placeholder="你的名字（可以不填）" style="width:100%;box-sizing:border-box;margin-top:12px;padding:10px;border-radius:10px;border:1px solid rgba(255,233,168,.3);background:rgba(255,255,255,.06);color:#fff;">
    <textarea id="xmas-reply-text" maxlength="300" rows="3" placeholder="写一句祝福…" style="width:100%;box-sizing:border-box;margin-top:8px;padding:10px;border-radius:10px;border:1px solid rgba(255,233,168,.3);background:rgba(255,255,255,.06);color:#fff;resize:vertical;"></textarea>
    <div style="display:flex;gap:8px;margin-top:10px;align-items:center;">
      <label style="padding:8px 12px;border:1px solid rgba(255,233,168,.35);border-radius:999px;font-size:13px;cursor:pointer;">📷 附一张照片（可选）<input id="xmas-reply-photo" type="file" accept="image/*" style="display:none;"></label>
      <span id="xmas-reply-photo-name" style="font-size:12px;opacity:.8;"></span>
    </div>
    <button id="xmas-reply-send" type="button" style="width:100%;margin-top:12px;padding:12px;border:none;border-radius:999px;background:#c0392b;color:#fff;font-size:15px;cursor:pointer;">送出祝福 🎄</button>
    <div id="xmas-reply-msg" style="margin-top:8px;font-size:13px;color:#ffe9a8;min-height:18px;"></div>
    <div id="xmas-reply-list-title" style="margin-top:14px;font-size:14px;font-weight:600;"></div>
    <div id="xmas-reply-list"></div>
  </div>
</div>
<script>
(function(){
  var SID = __SID_JSON__;
  var btn = document.getElementById('xmas-reply-btn');
  var panel = document.getElementById('xmas-reply-panel');
  var listEl = document.getElementById('xmas-reply-list');
  var titleEl = document.getElementById('xmas-reply-list-title');
  var msgEl = document.getElementById('xmas-reply-msg');
  var photoData = '';
  function el(tag, text, style){
    var e = document.createElement(tag);
    if (text != null) e.textContent = text;
    if (style) e.setAttribute('style', style);
    return e;
  }
  function render(replies){
    listEl.textContent = '';
    titleEl.textContent = '已经收到的祝福（' + replies.length + '）';
    if (!replies.length){
      listEl.appendChild(el('div', '还没有人留言，你来当第一个吧 💌', 'margin-top:8px;font-size:13px;opacity:.85;'));
      return;
    }
    replies.slice().reverse().forEach(function(r){
      var box = el('div', null, 'margin-top:10px;padding:10px;border-radius:12px;background:rgba(255,255,255,.05);border:1px solid rgba(255,233,168,.18);');
      var head = el('div', (r.name || '一位朋友') + ' · ' + String(r.ts || '').slice(5, 16).replace('T', ' '), 'font-size:12px;color:#ffe9a8;');
      box.appendChild(head);
      if (r.text) box.appendChild(el('div', r.text, 'margin-top:4px;font-size:14px;line-height:1.5;white-space:pre-wrap;word-break:break-word;'));
      if (r.photo){
        var img = document.createElement('img');
        img.src = r.photo;
        img.setAttribute('style', 'margin-top:8px;max-width:100%;border-radius:10px;display:block;');
        box.appendChild(img);
      }
      listEl.appendChild(box);
    });
  }
  function load(){
    fetch('/api/replies/' + SID).then(function(res){ return res.json(); })
      .then(function(d){ render(d.replies || []); })
      .catch(function(){ titleEl.textContent = '留言暂时没加载出来'; });
  }
  btn.addEventListener('click', function(){ panel.style.display = 'block'; load(); });
  document.getElementById('xmas-reply-close').addEventListener('click', function(){ panel.style.display = 'none'; });
  document.getElementById('xmas-reply-photo').addEventListener('change', function(ev){
    var file = ev.target.files && ev.target.files[0];
    if (!file) return;
    document.getElementById('xmas-reply-photo-name').textContent = file.name;
    var url = URL.createObjectURL(file);
    var img = new Image();
    img.onload = function(){
      var max = 1024, w = img.width, h = img.height;
      if (w > max || h > max){ var s = max / Math.max(w, h); w = Math.round(w * s); h = Math.round(h * s); }
      var c = document.createElement('canvas'); c.width = w; c.height = h;
      c.getContext('2d').drawImage(img, 0, 0, w, h);
      photoData = c.toDataURL('image/jpeg', 0.82);
      URL.revokeObjectURL(url);
    };
    img.onerror = function(){ msgEl.textContent = '这张照片没读出来，换一张试试'; };
    img.src = url;
  });
  document.getElementById('xmas-reply-send').addEventListener('click', function(){
    var name = document.getElementById('xmas-reply-name').value.trim();
    var text = document.getElementById('xmas-reply-text').value.trim();
    if (!text && !photoData){ msgEl.textContent = '写一句祝福，或者附一张照片吧'; return; }
    msgEl.textContent = '正在送出…';
    fetch('/api/replies/' + SID, {
      method: 'POST', headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({name: name, text: text, photo: photoData})
    }).then(function(res){ return res.json().then(function(d){ return {ok: res.ok, d: d}; }); })
      .then(function(r){
        if (!r.ok){ msgEl.textContent = (r.d && r.d.error) || '没送出去，再试一次'; return; }
        msgEl.textContent = '送到啦，对方打开这条链接就能看到 💌';
        document.getElementById('xmas-reply-text').value = '';
        photoData = '';
        document.getElementById('xmas-reply-photo-name').textContent = '';
        load();
      }).catch(function(){ msgEl.textContent = '网络好像不太稳，再试一次'; });
  });
})();
</script>
"""


def render_share(payload, sid=""):
    html = INDEX.decode("utf-8")
    html = html.replace('<body class="public-mode">', '<body class="public-mode share-mode">', 1)
    html = html.replace("./assets/", "/assets/")
    greeting = str(payload.get("greeting") or "").strip()
    if greeting:
        esc = html_lib.escape(greeting[:60], quote=True)
        html = html.replace(
            '<meta property="og:title" content="送你一棵圣诞树 🎄">',
            f'<meta property="og:title" content="{esc}">', 1)
        html = html.replace(
            "<title>Merry Christmas 🎄 手势圣诞树</title>",
            f"<title>{esc}</title>", 1)
    badge = (
        '<a href="/" style="position:fixed;right:12px;bottom:12px;z-index:9999;'
        "background:rgba(20,30,20,.72);color:#ffe9a8;padding:8px 14px;border-radius:999px;"
        'font-size:13px;text-decoration:none;backdrop-filter:blur(6px);">我也要做一棵 🎄</a>'
    )
    widget = REPLY_WIDGET.replace("__SID_JSON__", safe_json(sid)) if sid else ""
    inject = (
        f'<script type="application/json" id="xmas-gift">{safe_json(payload)}</script>\n{badge}\n{widget}\n'
    )
    idx = html.rfind("</body>")
    return (html[:idx] + inject + html[idx:]).encode("utf-8")


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        pass

    def send_bytes(self, code, data, ctype, extra=None):
        self.send_response(code)
        headers = {
            "Content-Type": ctype,
            "Content-Length": str(len(data)),
            "Cache-Control": "no-cache",
            "X-Content-Type-Options": "nosniff",
        }
        headers.update(extra or {})
        for k, v in headers.items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def send_json(self, code, obj):
        self.send_bytes(code, json.dumps(obj, ensure_ascii=False).encode(), "application/json; charset=utf-8")

    def do_GET(self):
        path = unquote(urlparse(self.path).path)
        if path == "/health":
            mem = {}
            try:
                for line in open("/proc/meminfo"):
                    k, v = line.split(":", 1)
                    if k in ("MemTotal", "MemAvailable"):
                        mem[k] = int(v.split()[0]) * 1024
            except Exception:
                pass
            st = os.statvfs(ROOT)
            return self.send_json(200, {
                "ok": True, "server": "xiaoman-1", "app": "christmas-tree",
                "uptime_seconds": int(time.time() - START),
                "shares": len(os.listdir(SHARES)),
                "memory": mem,
                "disk": {"total": st.f_blocks * st.f_frsize, "free": st.f_bavail * st.f_frsize},
            })
        if path.startswith("/s/"):
            sid = path[3:].strip("/")
            if not ID_RE.match(sid):
                return self.send_json(400, {"error": "bad id"})
            f = os.path.join(SHARES, sid + ".json")
            if not os.path.isfile(f):
                return self.send_bytes(404, "这个分享链接不存在或已失效。".encode(), "text/plain; charset=utf-8")
            payload = json.load(open(f, encoding="utf-8"))
            try:
                bump_stat(sid, "view", self.client_address[0], self.headers.get("User-Agent", ""))
            except Exception:
                pass
            return self.send_bytes(200, render_share(payload, sid), "text/html; charset=utf-8")
        if path.startswith("/api/replies/"):
            sid = path[len("/api/replies/"):].strip("/")
            if not ID_RE.match(sid):
                return self.send_json(400, {"error": "bad id"})
            if not os.path.isfile(os.path.join(SHARES, sid + ".json")):
                return self.send_json(404, {"error": "这个分享链接不存在或已失效"})
            return self.send_json(200, {"replies": load_replies(sid)})
        if path == "/":
            path = "/index.html"
        if path not in PUBLIC_FILES and not path.startswith(PUBLIC_PREFIXES):
            return self.send_bytes(404, b"not found", "text/plain")
        full = os.path.normpath(os.path.join(ROOT, path.lstrip("/")))
        allowed = (
            full in (os.path.join(ROOT, "index.html"), os.path.join(ROOT, "og.jpg"))
            or full.startswith(os.path.join(ROOT, "assets") + os.sep)
        )
        if not allowed or not os.path.isfile(full):
            return self.send_bytes(404, b"not found", "text/plain")
        ctype = mimetypes.guess_type(full)[0] or "application/octet-stream"
        if full.endswith(".html"):
            ctype = "text/html; charset=utf-8"
        extra = None
        if path.startswith("/assets/"):
            # Hashed asset filenames never change; let browsers cache them.
            extra = {"Cache-Control": "public, max-age=604800, immutable"}
        elif path == "/og.jpg":
            extra = {"Cache-Control": "public, max-age=86400"}
        with open(full, "rb") as fh:
            return self.send_bytes(200, fh.read(), ctype, extra)

    do_HEAD = do_GET

    def do_POST(self):
        path = unquote(urlparse(self.path).path)
        if path == "/api/stat":
            try:
                length = int(self.headers.get("Content-Length") or 0)
                data = json.loads(self.rfile.read(min(length, 4096)).decode("utf-8"))
                sid = str(data.get("id") or "")
                if ID_RE.match(sid) and data.get("event") in ("gesture",):
                    bump_stat(sid, "gesture")
            except Exception:
                pass
            return self.send_json(200, {"ok": True})
        if path.startswith("/api/replies/"):
            sid = path[len("/api/replies/"):].strip("/")
            if not ID_RE.match(sid):
                return self.send_json(400, {"error": "bad id"})
            if not os.path.isfile(os.path.join(SHARES, sid + ".json")):
                return self.send_json(404, {"error": "这个分享链接不存在或已失效"})
            fwd = (self.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
            if rate_limited(fwd or self.client_address[0], bucket="reply", limit=10):
                return self.send_json(429, {"error": "留言太频繁了，过一会儿再试"})
            try:
                length = int(self.headers.get("Content-Length") or 0)
            except ValueError:
                length = 0
            if length <= 0 or length > MAX_REPLY_PHOTO_CHARS + 65536:
                return self.send_json(413, {"error": "照片太大了，换一张小一点的"})
            try:
                data = json.loads(self.rfile.read(length).decode("utf-8"))
            except Exception:
                return self.send_json(400, {"error": "数据格式不对"})
            if not isinstance(data, dict):
                return self.send_json(400, {"error": "数据格式不对"})
            name = str(data.get("name") or "").strip()[:30]
            text = str(data.get("text") or "").strip()[:300]
            photo = data.get("photo") or ""
            if photo:
                if not isinstance(photo, str) or len(photo) > MAX_REPLY_PHOTO_CHARS:
                    return self.send_json(413, {"error": "照片太大了，换一张小一点的"})
                if not re.match(r"^data:image/(jpeg|png|webp);base64,[A-Za-z0-9+/=]+$", photo):
                    return self.send_json(400, {"error": "照片格式不对"})
            if not text and not photo:
                return self.send_json(400, {"error": "写一句祝福，或者附一张照片吧"})
            entry = add_reply(sid, name, text, photo)
            if entry is None:
                return self.send_json(409, {"error": "这棵树收到的祝福已经很多啦"})
            try:
                bump_stat(sid, "reply")
            except Exception:
                pass
            return self.send_json(200, {"ok": True, "reply": entry})
        if path != "/api/share":
            return self.send_json(404, {"error": "not found"})
        fwd = (self.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
        if rate_limited(fwd or self.client_address[0]):
            return self.send_json(429, {"error": "生成太频繁了，过一会儿再试"})
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0 or length > MAX_BODY:
            return self.send_json(413, {"error": "内容太大，删掉大视频或大音乐再试"})
        raw = self.rfile.read(length)
        try:
            payload = json.loads(raw.decode("utf-8"))
        except Exception:
            return self.send_json(400, {"error": "数据格式不对"})
        if not isinstance(payload, dict) or not isinstance(payload.get("cards", []), list):
            return self.send_json(400, {"error": "数据格式不对"})
        cards = []
        for c in payload.get("cards")[:24]:
            if not isinstance(c, dict) or not isinstance(c.get("src"), str):
                continue
            cards.append({
                "type": str(c.get("type") or "image")[:16],
                "src": c["src"],
                "caption": str(c.get("caption") or "")[:200],
            })
        audio = payload.get("audio")
        if isinstance(audio, dict) and isinstance(audio.get("src"), str):
            audio = {"name": str(audio.get("name") or "")[:200], "src": audio["src"]}
        else:
            audio = None
        note = payload.get("note") if isinstance(payload.get("note"), dict) else None
        if note is not None and len(json.dumps(note, ensure_ascii=False)) > 65536:
            note = None
        clean = {
            "greeting": str(payload.get("greeting") or "")[:200],
            "note": note,
            "showCode": bool(payload.get("showCode")),
            "cards": cards,
            "audio": audio,
        }
        sid = secrets.token_urlsafe(6).replace("-", "_")
        with open(os.path.join(SHARES, sid + ".json"), "w", encoding="utf-8") as fh:
            json.dump(clean, fh, ensure_ascii=False)
        host = self.headers.get("X-Forwarded-Host") or self.headers.get("Host") or "xiaoman-web.go.altare.global"
        if host.startswith("sg-sgp07.altare.global"):
            host = "xiaoman-web.go.altare.global"
        scheme = "https" if "altare" in host else "http"
        return self.send_json(200, {"id": sid, "url": f"{scheme}://{host}/s/{sid}"})


if __name__ == "__main__":
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
