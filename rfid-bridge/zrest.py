# -*- coding: utf-8 -*-
"""
Zebra IoT Connector *local REST API* of the ATR7000 (https://<reader>/cloud/...), used to set the Directionality
operating mode. Documented in the Zebra IoT Connector docs (Local Deployment REST API Guide):
  GET  /cloud/localRestLogin   (HTTP Basic) -> JWT, then  Authorization: Bearer <jwt>  on every call
  GET  /cloud/mode   PUT /cloud/mode (operatingMode body)   PUT /cloud/start   PUT /cloud/stop
The credentials are used for the one request only; they are never stored or logged.
"""
import base64
import json
import re
import ssl
import urllib.error
import os
import urllib.request

from paths import DATA_DIR
SAVE = os.path.join(str(DATA_DIR), "zebra_rest.json")   # git-ignored; user/password per reader, kept only on this machine


class ZError(Exception):
    pass


_CTX = ssl.create_default_context()
_CTX.check_hostname = False          # the reader presents a self-signed certificate
_CTX.verify_mode = ssl.CERT_NONE


def _do(host, path, method="GET", headers=None, body=None, timeout=30):
    data = None if body is None else json.dumps(body).encode("utf-8")
    h = dict(headers or {})
    if data is not None:
        h["Content-Type"] = "application/json"
    req = urllib.request.Request("https://%s%s" % (host, path), data=data, method=method, headers=h)
    try:
        with urllib.request.urlopen(req, context=_CTX, timeout=timeout) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")
    except (urllib.error.URLError, OSError) as e:
        raise ZError("เชื่อมต่อ reader ไม่ได้: %s" % getattr(e, "reason", e))


def _msg(txt):
    try:
        j = json.loads(txt)
        if isinstance(j, dict):
            return str(j.get("message") or j.get("error") or txt)
    except ValueError:
        pass
    return txt.strip()[:300]


def login(host, user, password):
    basic = "Basic " + base64.b64encode(("%s:%s" % (user, password)).encode("utf-8")).decode()
    st, txt = _do(host, "/cloud/localRestLogin", headers={"Authorization": basic})
    if st != 200:
        raise ZError("ล็อกอินไม่ผ่าน: %s" % _msg(txt))
    tok = None
    try:
        j = json.loads(txt)
        if isinstance(j, dict):
            tok = j.get("message") or j.get("token") or j.get("jwt") or j.get("access_token")
        elif isinstance(j, str):
            tok = j
    except ValueError:
        tok = txt.strip().strip('"')
    if not tok or not re.match(r"^[\w\-.=]+$", str(tok)):
        raise ZError("ล็อกอินแล้วแต่ไม่พบ token ในคำตอบ")
    return str(tok)


OPS = {"get": ("GET", "/cloud/mode"), "set": ("PUT", "/cloud/mode"),
       "start": ("PUT", "/cloud/start"), "stop": ("PUT", "/cloud/stop")}


def run(op, host, user, password, body=None):
    if op not in OPS:
        raise ZError("คำสั่งไม่ถูกต้อง")
    if not re.match(r"^[A-Za-z0-9.\-]{1,253}$", host or ""):
        raise ZError("ที่อยู่ reader ไม่ถูกต้อง")
    if not user or not password:
        raise ZError("ต้องใส่ผู้ใช้และรหัสผ่านของ reader")
    method, path = OPS[op]
    tok = login(host, user, password)
    st, txt = _do(host, path, method, {"Authorization": "Bearer " + tok}, body if op == "set" else None)
    if st != 200:
        raise ZError("reader ปฏิเสธ (%d): %s" % (st, _msg(txt)))
    try:
        return json.loads(txt) if txt.strip() else {}
    except ValueError:
        return {"raw": txt[:500]}


def _all():
    try:
        with open(SAVE, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def load_saved(host):
    v = _all().get(host)
    return v if isinstance(v, dict) and v.get("user") and v.get("password") else None


def save(host, user, password):
    d = _all()
    d[host] = {"user": user, "password": password}
    fd = os.open(SAVE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(d, f)
    try:
        os.chmod(SAVE, 0o600)
    except OSError:
        pass


def forget(host):
    d = _all()
    if d.pop(host, None) is not None:
        fd = os.open(SAVE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(d, f)
