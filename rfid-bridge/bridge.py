"""
ATR7000 RFID Bridge (zero dependencies, Python 3.8+)

ATR7000 --HTTP POST--> :8080/rfid  --WebSocket--> :8765 --> Floor 360 Test Lab HTML

Endpoints (HTTP, port 8080):
  POST /rfid       receive Zebra IoT Connector payload (any JSON)
  POST /simulate   inject a fake tag read: {"epc":"...","beam_id":10,"rssi":-50}
  GET  /health     status + counters
  GET  /last       last 20 raw payloads (to inspect the real format)

Every raw payload is appended to raw_payloads.jsonl so the parser can be fixed
against the real format the reader sends.
"""
import asyncio
import base64
import hashlib
import json
import os
import re
import socket
import struct
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import llrp
import rm

import paths
CONFIG_FILE = paths.DATA_DIR / "bridge_config.json"
DEFAULT_CONFIG = {"llrp_host": "192.168.50.100", "llrp_tls": True, "llrp_port": None,
                  "http_port": 18080, "ws_port": 8765}


def load_config():
    """bridge_config.json (written by the Settings page at /config). Missing or bad file -> defaults."""
    cfg = dict(DEFAULT_CONFIG)
    try:
        with open(CONFIG_FILE, encoding="utf-8") as f:
            d = json.load(f)
        if isinstance(d, dict):
            cfg.update({k: v for k, v in d.items() if k in DEFAULT_CONFIG})
    except (OSError, ValueError):
        pass
    return cfg


CFG = load_config()
HTTP_PORT = int(os.environ.get("ATR7000_HTTP_PORT", CFG["http_port"]))
WS_PORT = int(os.environ.get("ATR7000_WS_PORT", CFG["ws_port"]))
PAGE_FILE = (paths.BUNDLE_DIR / "web" if paths.FROZEN else paths.HERE.parent / "web") / "ATR7000_Floor_360_RFID_Test_Lab.html"
HOST = "0.0.0.0"
RAW_LOG = paths.DATA_DIR / "raw_payloads.jsonl"
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

clients = set()
llrp_client = None   # set in main(); the page can ask it for a focus scan
recent = []
stats = {"posts": 0, "tags": 0, "dropped_no_beam": 0, "started": time.time()}

EPC_KEYS = ("idHex", "epc", "EPC", "tagId", "tagID", "tag_id", "tagIdHex", "id")
BEAM_KEYS = ("beam_id", "beamId", "antenna", "antennaID", "antennaId", "antenna_id", "antennaPort", "beam")
RSSI_KEYS = ("peakRssi", "peak_rssi", "rssi", "RSSI", "PeakRSSI")
TIME_KEYS = ("timestamp", "firstSeenTimestamp", "lastSeenTimestamp", "ts", "time", "eventTime")


def first(d, keys):
    for k in keys:
        if k in d and d[k] not in (None, ""):
            return d[k]
    return None


def extract(node, out, ctx=None):
    """Walk any JSON and collect dicts that look like a tag read."""
    ctx = ctx or {}
    if isinstance(node, list):
        for x in node:
            extract(x, out, ctx)
    elif isinstance(node, dict):
        merged = dict(ctx)
        for k in BEAM_KEYS + RSSI_KEYS + TIME_KEYS:
            if k in node and not isinstance(node[k], (dict, list)):
                merged[k] = node[k]
        epc = first(node, EPC_KEYS)
        if epc is not None and not isinstance(epc, (dict, list)):
            beam = first(merged, BEAM_KEYS)
            rssi = first(merged, RSSI_KEYS)
            ts = first(merged, TIME_KEYS)
            out.append({"epc": str(epc).strip(), "beam": beam, "rssi": rssi, "ts": ts})
        for v in node.values():
            if isinstance(v, (dict, list)):
                extract(v, out, merged)


def iso(ts):
    if isinstance(ts, (int, float)):
        if ts > 1e14:
            ts /= 1e6   # microseconds
        elif ts > 1e11:
            ts /= 1e3   # milliseconds
        return datetime.fromtimestamp(ts, timezone.utc).astimezone().isoformat()
    if isinstance(ts, str) and ts:
        try:  # reader sends e.g. 2026-11-19T07:09:29.034+0000
            return datetime.fromisoformat(ts).astimezone().isoformat()
        except ValueError:
            return ts
    return datetime.now().astimezone().isoformat()


def to_events(payload):
    found = []
    extract(payload, found)
    events = []
    for f in found:
        try:
            beam = int(float(f["beam"]))
            rssi = float(f["rssi"])
        except (TypeError, ValueError):
            stats["dropped_no_beam"] += 1
            print("  ! tag %s skipped: beam/rssi missing (beam=%r rssi=%r)" % (f["epc"], f["beam"], f["rssi"]))
            continue
        events.append({"type": "tag_read", "epc": f["epc"], "beam_id": beam,
                       "rssi": rssi, "timestamp": iso(f["ts"]), "bridge_ts": round(time.time() * 1000, 3)})
    return events


# ---------------- WebSocket (minimal server, text frames out) ----------------
def ws_frame(text):
    data = text.encode("utf-8")
    n = len(data)
    if n < 126:
        head = struct.pack("!BB", 0x81, n)
    elif n < 65536:
        head = struct.pack("!BBH", 0x81, 126, n)
    else:
        head = struct.pack("!BBQ", 0x81, 127, n)
    return head + data


async def broadcast(obj):
    frame = ws_frame(json.dumps(obj))
    for w in list(clients):
        try:
            w.write(frame)
            await w.drain()
        except Exception:
            clients.discard(w)


async def ws_handler(reader, writer):
    try:
        head = await reader.readuntil(b"\r\n\r\n")
        lines = head.decode("latin1").split("\r\n")
        hdr = {}
        for ln in lines[1:]:
            if ":" in ln:
                k, v = ln.split(":", 1)
                hdr[k.strip().lower()] = v.strip()
        key = hdr.get("sec-websocket-key")
        if not key:
            writer.write(b"HTTP/1.1 400 Bad Request\r\n\r\n")
            await writer.drain()
            return
        acc = base64.b64encode(hashlib.sha1((key + WS_GUID).encode()).digest()).decode()
        writer.write(("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\n"
                      "Connection: Upgrade\r\nSec-WebSocket-Accept: %s\r\n\r\n" % acc).encode())
        await writer.drain()
        sock = writer.get_extra_info("socket")
        if sock is not None:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        clients.add(writer)
        print("[ws] client connected (%d total)" % len(clients))
        while True:
            b = await reader.readexactly(2)
            op = b[0] & 0x0F
            ln = b[1] & 0x7F
            if ln == 126:
                ln = struct.unpack("!H", await reader.readexactly(2))[0]
            elif ln == 127:
                ln = struct.unpack("!Q", await reader.readexactly(8))[0]
            mask = await reader.readexactly(4) if b[1] & 0x80 else b""
            payload = await reader.readexactly(ln) if ln else b""
            if op == 0x1:  # text frame from the page: {"cmd":"focus","beams":[...]}
                if mask:
                    payload = bytes(c ^ mask[i % 4] for i, c in enumerate(payload))
                handle_page_command(payload)
            if op == 0x8:
                break
            if op == 0x9:  # ping -> pong
                writer.write(bytes([0x8A, len(payload)]) + payload)
                await writer.drain()
    except (asyncio.IncompleteReadError, ConnectionError, asyncio.LimitOverrunError):
        pass
    finally:
        clients.discard(writer)
        print("[ws] client disconnected (%d left)" % len(clients))
        if not clients and llrp_client is not None:
            llrp_client.set_focus([], [])   # nobody is watching: back to the plain full sweep
            llrp_client.set_only(None)      # ...and back to reading every tag
        writer.close()


_rm_state = {"busy": False, "last": 0.0}


def start_rm_read():
    """Read-only admin facts over RM (login -> read -> logout) off the event loop; one at a time, at most every 3 s."""
    if _rm_state["busy"] or time.time() - _rm_state["last"] < 3:
        return
    _rm_state["busy"] = True
    _rm_state["last"] = time.time()
    loop = asyncio.get_running_loop()

    async def run():
        try:
            data = await loop.run_in_executor(None, rm.summary)
            obj = {"type": "reader_rm", "ok": True, "data": data}
        except rm.RMError as e:
            obj = {"type": "reader_rm", "ok": False, "msg": str(e)}
        except Exception as e:
            obj = {"type": "reader_rm", "ok": False, "msg": "ผิดพลาด: %s" % type(e).__name__}
        finally:
            _rm_state["busy"] = False
            _rm_state["last"] = time.time()
        await broadcast(obj)
    asyncio.ensure_future(run())


def start_rm_write(what, arg):
    """One admin write at a time (RM has a single session). Result goes back as reader_rm_write."""
    if _rm_state["busy"]:
        return
    _rm_state["busy"] = True
    loop = asyncio.get_running_loop()

    async def run():
        try:
            m = await loop.run_in_executor(None, rm.write, what, arg)
            if what in ("restart", "shutdown") and llrp_client is not None:
                llrp_client.expect_reboot()
            obj = {"type": "reader_rm_write", "what": what, "ok": True, "msg": m}
        except rm.RMError as e:
            obj = {"type": "reader_rm_write", "what": what, "ok": False, "msg": str(e)}
        except Exception as e:
            obj = {"type": "reader_rm_write", "what": what, "ok": False, "msg": "ผิดพลาด: %s" % type(e).__name__}
        finally:
            _rm_state["busy"] = False
            _rm_state["last"] = time.time()
        await broadcast(obj)
    asyncio.ensure_future(run())


def handle_page_command(payload):
    """Only one command is accepted: focus a few beams. Input is validated strictly."""
    try:
        msg = json.loads(payload.decode("utf-8"))
        if isinstance(msg, dict) and msg.get("cmd") == "scan":
            # run-time scan lab: {"cmd":"scan","ants":[301..397],"session":null|0..3,"flip":bool,"dwell":10..50}
            ants = msg.get("ants")
            if ants is not None:
                # any antenna the reader reports (ATR7000: up to 480 ids), or the default 301-397 beams before it has reported
                known = set(llrp_client.ant_tx) if llrp_client is not None else set()
                if not isinstance(ants, list) or not (1 <= len(ants) <= max(97, len(known))) or not all(
                        isinstance(b, int) and not isinstance(b, bool) and (b in known or 301 <= b <= 397) for b in ants):
                    return
            sess = msg.get("session", "keep")
            if sess != "keep" and sess is not None and (not isinstance(sess, int) or isinstance(sess, bool) or not 0 <= sess <= 3):
                return
            flip = msg.get("flip")
            if flip is not None and not isinstance(flip, bool):
                return
            dwell = msg.get("dwell")
            if dwell is not None and (not isinstance(dwell, int) or isinstance(dwell, bool) or not 15 <= dwell <= 50):
                return
            rfm = msg.get("rfmode", "keep")
            if rfm != "keep" and rfm is not None and (not isinstance(rfm, int) or isinstance(rfm, bool) or not 0 <= rfm <= 65535):
                return
            if llrp_client is not None:
                llrp_client.set_scan(ants, sess, flip, dwell, rfm)
            return
        if isinstance(msg, dict) and msg.get("cmd") == "readlog":
            # {"cmd":"readlog","on":true|false}: write every tag read to read_log/reads-<time>.csv (raw, one row per read)
            on = msg.get("on")
            if isinstance(on, bool):
                if on:
                    llrp.READ_LOG.start()
                else:
                    llrp.READ_LOG.stop()
            frame = ws_frame(json.dumps(dict(llrp.READ_LOG.status(), type="reader_readlog")))
            for w in list(clients):
                try:
                    w.write(frame)
                except Exception:
                    clients.discard(w)
            return
        if isinstance(msg, dict) and msg.get("cmd") == "only":
            # {"cmd":"only","epc":"<hex>"|null}: the reader answers only this tag (fast tracking); null = all tags again
            epc = msg.get("epcs", msg.get("epc"))
            if isinstance(epc, str):
                epc = [epc]
            if epc is not None and (not isinstance(epc, list) or len(epc) > 4 or not all(isinstance(e, str) and re.fullmatch(r"(?:[0-9A-Fa-f]{2}){4,32}", e) for e in epc)):
                return
            if llrp_client is not None:
                llrp_client.set_only([e.upper() for e in epc] if epc else None)
            return
        if isinstance(msg, dict) and msg.get("cmd") == "reader":
            # reader management over LLRP: {"cmd":"reader","op":"info"} or {"cmd":"reader","op":"power","dbm":10..36,"ants":[301..397]|null}
            op = msg.get("op")
            if op == "rm_info":
                start_rm_read()
            elif op in ("pause", "resume"):
                if llrp_client is not None:
                    llrp_client.request_op({"op": op})
            elif op == "rm_write":
                what, arg = msg.get("what"), msg.get("arg")
                need = {"restart": "RESTART", "shutdown": "SHUTDOWN"}.get(what)
                if what in ("set_name", "set_ntp", "sync_time", "set_watchdog", "restart", "shutdown") and (need is None or msg.get("confirm") == need):
                    start_rm_write(what, arg)
            elif op == "info":
                if llrp_client is not None:
                    llrp_client.request_op({"op": "info"})
            elif op == "range_cal":
                epc, dist = msg.get("epc"), msg.get("d")
                if isinstance(epc, str) and re.fullmatch(r"(?:[0-9A-Fa-f]{2}){4,32}", epc) and isinstance(dist, (int, float)) and not isinstance(dist, bool) and 0.5 <= dist <= 60 and llrp_client is not None:
                    llrp_client.request_op({"op": "range_cal", "epc": epc, "d": float(dist)})
            elif op == "range_clear":
                if llrp_client is not None:
                    llrp_client.request_op({"op": "range_clear"})
            elif op == "power":
                dbm = msg.get("dbm")
                ants = msg.get("ants")
                if isinstance(dbm, bool) or not isinstance(dbm, (int, float)) or not 10 <= dbm <= 36:
                    return
                if ants is not None and (not isinstance(ants, list) or not (1 <= len(ants) <= 97) or not all(isinstance(b, int) and not isinstance(b, bool) and 301 <= b <= 397 for b in ants)):
                    return
                if llrp_client is not None:
                    llrp_client.request_op({"op": "power", "dbm": float(dbm), "ants": ants})
            return
        if not isinstance(msg, dict) or msg.get("cmd") != "focus":
            return
        beams = msg.get("beams", [])
        if not isinstance(beams, list) or len(beams) > 24:
            return
        clean = lambda xs: [b for b in xs if isinstance(b, int) and not isinstance(b, bool) and 1 <= b <= 9999]
        ring = msg.get("ring", [])
        if not isinstance(ring, list) or len(ring) > 48:
            ring = []
        if llrp_client is not None:
            llrp_client.set_focus(clean(beams), clean(ring))
    except (ValueError, UnicodeDecodeError):
        pass


# ---------------- HTTP receiver ----------------
async def read_body(reader, hdr):
    if hdr.get("transfer-encoding", "").lower() == "chunked":
        body = b""
        while True:
            size = int((await reader.readline()).strip().split(b";")[0] or b"0", 16)
            if size == 0:
                await reader.readline()
                break
            body += await reader.readexactly(size)
            await reader.readline()
        return body
    n = int(hdr.get("content-length", "0") or 0)
    return await reader.readexactly(n) if n else b""


STATE_FILE = str(paths.DATA_DIR / "page_state.json")


def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def save_state(st):
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False)
    __import__("os").replace(tmp, STATE_FILE)


def respond(writer, code, obj):
    body = json.dumps(obj).encode()
    reason = {200: "OK", 400: "Bad Request", 404: "Not Found"}.get(code, "OK")
    writer.write(("HTTP/1.1 %d %s\r\nContent-Type: application/json\r\n"
                  "Access-Control-Allow-Origin: *\r\nContent-Length: %d\r\nConnection: close\r\n\r\n"
                  % (code, reason, len(body))).encode() + body)


async def http_handler(reader, writer):
    peer = writer.get_extra_info("peername")
    _s = writer.get_extra_info("socket")
    if _s is not None:
        _s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    try:
        head = await reader.readuntil(b"\r\n\r\n")
        lines = head.decode("latin1").split("\r\n")
        method, path, _ = lines[0].split(" ", 2)
        hdr = {}
        for ln in lines[1:]:
            if ":" in ln:
                k, v = ln.split(":", 1)
                hdr[k.strip().lower()] = v.strip()
        body = await read_body(reader, hdr)
        raw_path = path
        path = path.split("?")[0]

        if method == "OPTIONS":
            writer.write(b"HTTP/1.1 204 No Content\r\nAccess-Control-Allow-Origin: *\r\n"
                         b"Access-Control-Allow-Headers: *\r\nAccess-Control-Allow-Methods: *\r\nContent-Length: 0\r\n\r\n")
        elif method == "GET" and path in ("/", "/index.html"):
            page = PAGE_FILE.read_bytes().decode("utf-8").replace(
                "window.ATR_BRIDGE=null;",
                "window.ATR_BRIDGE={http:%d,ws:%d};" % (HTTP_PORT, WS_PORT), 1)
            body = page.encode("utf-8")
            writer.write(("HTTP/1.1 200 OK\r\nContent-Type: text/html; charset=utf-8\r\n"
                          "Content-Length: %d\r\nConnection: close\r\n\r\n" % len(body)).encode() + body)
        elif method == "GET" and path == "/config":
            body = CONFIG_PAGE.encode("utf-8")
            writer.write(("HTTP/1.1 200 OK\r\nContent-Type: text/html; charset=utf-8\r\n"
                          "Content-Length: %d\r\nConnection: close\r\n\r\n" % len(body)).encode() + body)
        elif method == "GET" and path == "/settings":
            respond(writer, 200, dict(CFG, http_port_running=HTTP_PORT, ws_port_running=WS_PORT, local_ips=local_ipv4s(), saved=CONFIG_FILE.exists()))
        elif method == "POST" and path == "/config":
            if not peer or peer[0] not in ("127.0.0.1", "::1"):
                respond(writer, 403, {"ok": False, "error": "ตั้งค่าได้จากเครื่องนี้เท่านั้น"})
            else:
                try:
                    new = validate_config(json.loads(body.decode("utf-8") or "{}"))
                    save_config(new)
                    respond(writer, 200, {"ok": True, "http_port": new["http_port"], "restarting": True})
                    await writer.drain()
                    asyncio.get_running_loop().call_later(1.0, restart_self)
                    return
                except ValueError as ex:
                    respond(writer, 400, {"ok": False, "error": str(ex)})
        elif method == "GET" and path == "/test-reader":
            if not peer or peer[0] not in ("127.0.0.1", "::1"):
                respond(writer, 403, {"ok": False, "msg": "ทดสอบได้จากเครื่องนี้เท่านั้น"})
            else:
                from urllib.parse import parse_qs, urlsplit
                q = parse_qs(urlsplit(raw_path).query)
                ok, msg = await test_reader((q.get("host") or [""])[0], (q.get("port") or ["5085"])[0])
                respond(writer, 200, {"ok": ok, "msg": msg})
        elif method == "GET" and path == "/scan-readers":
            if not peer or peer[0] not in ("127.0.0.1", "::1"):
                respond(writer, 403, {"ok": False, "msg": "ค้นหาได้จากเครื่องนี้เท่านั้น"})
            else:
                nets = local_subnets()
                readers = await scan_readers(nets)
                respond(writer, 200, {"ok": True, "nets": nets, "readers": readers})
        elif method == "POST" and path == "/zebra-rest":
            if not peer or peer[0] not in ("127.0.0.1", "::1"):
                respond(writer, 403, {"ok": False, "msg": "ตั้งค่าได้จากเครื่องนี้เท่านั้น"})
            else:
                import zrest
                try:
                    req = json.loads(body.decode("utf-8") or "{}")
                    host = req.get("host") or CFG.get("llrp_host") or ""
                    if req.get("op") == "status":
                        respond(writer, 200, {"ok": True, "saved": bool(zrest.load_saved(host)), "user": (zrest.load_saved(host) or {}).get("user", "")})
                        await writer.drain()
                        return
                    if req.get("op") == "forget":
                        zrest.forget(host)
                        respond(writer, 200, {"ok": True, "saved": False})
                        await writer.drain()
                        return
                    user, pw = req.get("user") or "", req.get("password") or ""
                    if not (user and pw):
                        sv = zrest.load_saved(host)
                        if sv:
                            user, pw = sv["user"], sv["password"]
                    res = await asyncio.get_running_loop().run_in_executor(
                        None, lambda: zrest.run(req.get("op"), host, user, pw, req.get("body")))
                    if req.get("remember") and req.get("user") and req.get("password"):
                        zrest.save(host, user, pw)       # only after the reader accepted the login
                    respond(writer, 200, {"ok": True, "result": res, "saved": bool(zrest.load_saved(host))})
                except (zrest.ZError, ValueError) as ex:
                    respond(writer, 200, {"ok": False, "msg": str(ex)})
        elif method == "POST" and path == "/restart":
            if not peer or peer[0] not in ("127.0.0.1", "::1"):
                respond(writer, 403, {"ok": False, "error": "รีสตาร์ตได้จากเครื่องนี้เท่านั้น"})
            else:
                respond(writer, 200, {"ok": True, "restarting": True})
                await writer.drain()
                asyncio.get_running_loop().call_later(0.8, restart_self)
                return
        elif method == "GET" and path == "/health":
            respond(writer, 200, {"ok": True, "ws_clients": len(clients), "uptime_s": int(time.time() - stats["started"]), **stats})
        elif method == "GET" and path == "/state":
            respond(writer, 200, load_state())
        elif method == "POST" and path == "/state":
            try:
                req = json.loads(body.decode("utf-8") or "{}")
                st = load_state()
                for k, v in (req.get("set") or {}).items():
                    if isinstance(k, str) and k.startswith("atr_") and isinstance(v, str) and len(v) < 6_000_000:
                        st[k] = v
                for k in req.get("del") or []:
                    st.pop(k, None)
                save_state(st)
                respond(writer, 200, {"ok": True})
            except (ValueError, OSError, AttributeError):
                respond(writer, 400, {"ok": False})
        elif method == "GET" and path == "/last":
            respond(writer, 200, recent[-20:])
        elif method == "POST" and path in ("/rfid", "/simulate", "/"):
            try:
                payload = json.loads(body.decode("utf-8-sig") or "null")
            except ValueError:
                # keep non-JSON payloads too, so the real format can be inspected
                payload = {"_non_json": body.decode("latin1")[:4000]}
            stats["posts"] += 1
            rec = {"t": datetime.now().astimezone().isoformat(), "from": peer[0] if peer else None,
                   "path": path, "payload": payload}
            recent.append(rec)
            del recent[:-200]
            with RAW_LOG.open("a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            events = to_events(payload)
            stats["tags"] += len(events)
            print("[http] POST %s from %s: %d bytes -> %d tag(s) -> %d ws client(s)"
                  % (path, rec["from"], len(body), len(events), len(clients)))
            for e in events:
                print("   EPC %s beam %s rssi %s" % (e["epc"], e["beam_id"], e["rssi"]))
                await broadcast(e)
            respond(writer, 200, {"ok": True, "tags": len(events)})
        else:
            respond(writer, 404, {"ok": False, "error": "not found"})
        await writer.drain()
    except Exception as ex:
        print("[http] error:", ex)
    finally:
        writer.close()


def local_ipv4s():
    """IPv4 addresses of this PC (no packets are sent: the UDP connect only picks the outgoing interface)"""
    ips = []
    try:
        for ip in socket.gethostbyname_ex(socket.gethostname())[2]:
            if not ip.startswith("127.") and ip not in ips:
                ips.append(ip)
    except OSError:
        pass
    try:
        probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        probe.connect(("1.1.1.1", 80))
        ip = probe.getsockname()[0]
        probe.close()
        if ip not in ips and not ip.startswith("127."):
            ips.insert(0, ip)
    except OSError:
        pass
    return ips


def all_ipv4s():
    """every IPv4 address of this PC, one per network adapter, link-local 169.254.x.x included.
    local_ipv4s() only sees the primary adapter, so a reader cabled straight to a second adapter
    (a reset ATR7000 falls back to 169.254.x.x) was never scanned."""
    import re
    import subprocess
    ips = list(local_ipv4s())
    try:
        if sys.platform.startswith("win"):
            out = subprocess.run(["ipconfig"], capture_output=True, text=True, timeout=5).stdout
            found = re.findall(r"IPv4[^:\n]*:\s*(\d+\.\d+\.\d+\.\d+)", out)
        else:
            out = subprocess.run(["ifconfig"], capture_output=True, text=True, timeout=5).stdout
            found = re.findall(r"\binet (\d+\.\d+\.\d+\.\d+)", out)
        for ip in found:
            if not ip.startswith("127.") and ip not in ips:
                ips.append(ip)
    except (OSError, subprocess.SubprocessError):
        pass
    return ips


def local_subnets():
    """the /24 networks this PC is on (link-local 169.254.x.x included: a factory-reset reader uses it)"""
    nets = []
    for ip in all_ipv4s():
        net = ip.rsplit(".", 1)[0]
        if net not in nets:
            nets.append(net)
    return nets


async def scan_readers(nets, ports=(5084, 5085, 443), timeout=0.8, concurrency=96):
    """TCP-probe every host of the given /24 networks for LLRP ports (no LLRP messages are sent)"""
    sem = asyncio.Semaphore(concurrency)
    found = []
    own = set(all_ipv4s())  # this PC is not a reader

    async def probe(ip, port):
        if ip in own:
            return
        async with sem:
            try:
                _r, w = await asyncio.wait_for(asyncio.open_connection(ip, port), timeout)
                w.close()
                found.append({"ip": ip, "port": port})
            except (OSError, asyncio.TimeoutError):
                pass

    await asyncio.gather(*(probe("%s.%d" % (net, h), port)
                           for net in nets for h in range(1, 255) for port in ports))
    return sorted(found, key=lambda r: (tuple(int(o) for o in r["ip"].split(".")), r["port"]))


async def test_reader(host, port):
    """open a TCP connection to the reader's LLRP port and close it again (sends no LLRP messages)"""
    import ipaddress
    host = host.strip()
    try:
        ipaddress.ip_address(host)
        port = int(port)
        if not 1 <= port <= 65535:
            raise ValueError
    except ValueError:
        return False, "IP หรือพอร์ตไม่ถูกต้อง"
    try:
        _r, w = await asyncio.wait_for(asyncio.open_connection(host, port), 3)
        w.close()
        return True, "เชื่อมต่อได้ reader ตอบที่ %s:%d" % (host, port)
    except asyncio.TimeoutError:
        return False, "ไม่ตอบภายใน 3 วินาที (ตรวจ IP และให้ PC อยู่วงเดียวกับ reader)"
    except ConnectionRefusedError:
        return False, "พอร์ต %d ปฏิเสธ (ตรวจว่า LLRP บน reader เปิดอยู่)" % port
    except OSError as ex:
        return False, "เชื่อมต่อไม่ได้: %s" % (ex.strerror or ex)


def validate_config(req):
    import ipaddress
    out = dict(CFG)
    host = str(req.get("llrp_host") or "").strip()
    if not host:
        raise ValueError("กรุณากรอก IP ของ reader")
    try:
        ipaddress.ip_address(host)
    except ValueError:
        raise ValueError("IP ของ reader ไม่ถูกต้อง")
    out["llrp_host"] = host
    out["llrp_tls"] = bool(req.get("llrp_tls"))
    lp = req.get("llrp_port")
    out["llrp_port"] = None if lp in (None, "") else int(lp)
    for k, label in (("http_port", "พอร์ตรับข้อมูล HTTP"), ("ws_port", "พอร์ต WebSocket")):
        if req.get(k) in (None, ""):
            raise ValueError("กรุณากรอก" + label)
        v = int(req[k])
        if not 1024 <= v <= 65535:
            raise ValueError("พอร์ตต้องอยู่ระหว่าง 1024-65535")
        out[k] = v
    if out["http_port"] == out["ws_port"]:
        raise ValueError("พอร์ต HTTP และ WebSocket ต้องไม่ซ้ำกัน")
    if out["llrp_port"] is not None and not 1 <= out["llrp_port"] <= 65535:
        raise ValueError("พอร์ต LLRP ไม่ถูกต้อง")
    return out


def save_config(cfg):
    tmp = str(CONFIG_FILE) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    os.replace(tmp, CONFIG_FILE)


def restart_self():
    """re-run this bridge with the same arguments so the saved ports and reader IP take effect"""
    print("[config] restarting bridge to apply settings")
    sys.stdout.flush()
    os.execv(sys.executable, [sys.executable] + sys.argv)


CONFIG_PAGE = """<!doctype html><html lang="th"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>ตั้งค่า ATR7000 Bridge</title><style>
body{font-family:Tahoma,sans-serif;max-width:560px;margin:24px auto;padding:0 16px;color:#1d2433}
h1{font-size:22px;color:#0b6bcb}label{display:block;margin-top:14px;font-weight:bold}
input[type=text],input[type=number]{width:100%;padding:8px;font-size:16px;box-sizing:border-box;margin-top:4px}
.hint{color:#5b6475;font-size:13px}button{margin-top:20px;padding:10px 18px;font-size:16px;background:#0b6bcb;color:#fff;border:0;border-radius:4px}
#msg{margin-top:14px;font-weight:bold}</style></head><body>
<h1>ตั้งค่า ATR7000 Bridge</h1>
<p class="hint">บันทึกแล้วโปรแกรมจะเริ่มใหม่อัตโนมัติ ตั้งค่าได้จากเครื่องนี้เท่านั้น</p>
<p class="hint">หน้านี้คือ <b>หน้าตั้งค่า ATR7000 Bridge</b> (URL: /config) ทุกช่องกรอกเอง</p>
<p><b>IP ของเครื่องนี้ (วง LAN):</b> <span id="localIps">กำลังโหลด…</span></p>
<label>IP ของ reader (ATR7000)<input id="llrp_host" type="text" placeholder="กรอกเอง เช่น 192.168.x.x"></label>
<label><input id="llrp_tls" type="checkbox" style="width:auto"> ใช้ TLS (พอร์ต 5085) ถ้าไม่ติ๊ก ใช้ plain (พอร์ต 5084)</label>
<label>พอร์ต LLRP (เว้นว่างเพื่อใช้ค่ามาตรฐาน)<input id="llrp_port" type="number" min="1" max="65535"></label>
<label>พอร์ตรับข้อมูล HTTP (ของ IoT Connector)<input id="http_port" type="number" min="1024" max="65535" placeholder="กรอกเอง"></label>
<label>พอร์ต WebSocket (หน้าจอรับ tag)<input id="ws_port" type="number" min="1024" max="65535" placeholder="กรอกเอง"></label>
<button id="save">บันทึกและเริ่มใหม่</button>
<p id="msg"></p>
<p class="hint"><a id="openLab" href="/">เปิดหน้าทดสอบ</a></p>
<script>
const $=id=>document.getElementById(id);
fetch('/settings').then(r=>r.json()).then(c=>{
  $('localIps').textContent=(c.local_ips&&c.local_ips.length)?c.local_ips.join(', '):'ไม่พบ IP (ตรวจการเชื่อมต่อเครือข่าย)';
  // values that have a standard default are filled in; the reader IP is always typed by the user
  if(!$('http_port').value)$('http_port').value=c.http_port;
  if(!$('ws_port').value)$('ws_port').value=c.ws_port;
  $('llrp_tls').checked=!!c.llrp_tls;
});
$('save').onclick=async()=>{
  const num=id=>$(id).value?Number($(id).value):null;
  const body={llrp_host:$('llrp_host').value.trim(),llrp_tls:$('llrp_tls').checked,
    llrp_port:num('llrp_port'),http_port:num('http_port'),ws_port:num('ws_port')};
  const r=await fetch('/config',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
  const j=await r.json();
  if(!j.ok){$('msg').textContent=j.error;return}
  $('msg').textContent='บันทึกแล้ว กำลังเริ่มใหม่…';
  setTimeout(()=>{location.href='http://'+location.hostname+':'+j.http_port+'/config'},4000);
};
</script></body></html>"""


def emit_sync(obj):
    """Push one event to every WebSocket client right now (used by the LLRP stream)."""
    stats["tags"] += 1
    frame = ws_frame(json.dumps(obj))
    for w in list(clients):
        try:
            w.write(frame)
        except Exception:
            clients.discard(w)


def arg(name, default=None):
    if name in sys.argv:
        i = sys.argv.index(name)
        if i + 1 < len(sys.argv):
            return sys.argv[i + 1]
    return default


async def main():
    http = await asyncio.start_server(http_handler, HOST, HTTP_PORT)
    ws = await asyncio.start_server(ws_handler, HOST, WS_PORT)
    print("ATR7000 RFID Bridge")
    print("  Test page     : http://localhost:%d/" % HTTP_PORT)
    print("  Settings      : http://localhost:%d/config" % HTTP_PORT)
    print("  HTTP receiver : http://<this-pc-ip>:%d/rfid   (set this in ATR7000 IoT Connector)" % HTTP_PORT)
    print("  WebSocket     : ws://localhost:%d              (set this in the HTML page)" % WS_PORT)
    print("  Raw log       : %s" % RAW_LOG)
    print("  Ctrl+C to stop\n")
    if paths.FROZEN:
        # packaged .exe: open the test page; the page itself shows the reader-connect dialog when not connected
        import webbrowser
        webbrowser.open("http://localhost:%d/" % HTTP_PORT)
    tasks = [http.serve_forever(), ws.serve_forever()]
    if "--no-llrp" not in sys.argv:
        a, b = arg("--ants", "301-397").split("-")
        ants = list(range(int(a), int(b) + 1))
        # LLRP is a client connection initiated by this bridge. Keep the reader
        # address explicit so a stale address cannot silently reconnect to a
        # different unit (or appear to lock out the PC's own IP).
        host = arg("--llrp-host", os.environ.get("ATR7000_LLRP_HOST", CFG["llrp_host"]))
        tls = "--llrp-plain" not in sys.argv and bool(CFG["llrp_tls"])
        port = int(arg("--llrp-port", CFG["llrp_port"] or (5085 if tls else 5084)))   # reader defaults: 5085 secure, 5084 plain
        print("  LLRP          : %s:%d (%s) antennas %s-%s  [--no-llrp to disable]" % (host, port, "TLS" if tls else "plain", a, b))
        if "--log-reads" in sys.argv:
            print("  Read log      : %s (--log-reads)" % llrp.READ_LOG.start())
        dwell = int(arg("--dwell", "15"))
        print("  LLRP dwell    : %d ms per beam (--dwell N, 0 = reader default)" % dwell)
        sess = arg("--session")
        if sess is not None:
            llrp.SESSION = int(sess)
            print("  LLRP session  : S%d (--session N, default = the reader's own setting)" % llrp.SESSION)
        ph = arg("--phase")
        if ph is not None:
            llrp.PHASE_FLAGS = int(ph, 0)
            llrp.DEBUG_CUSTOM = "--phase-debug" in sys.argv
            print("  LLRP phase    : MotoTagReportContentSelector flags 0x%02x (--phase HEX, experimental)" % llrp.PHASE_FLAGS)
        if "--flip" in sys.argv:
            llrp.QUERY_FLIP = bytes([0, 1])
            print("  LLRP A/B flip : on (--flip)")
        client = llrp.LlrpClient(host, port, tls, ants, emit_sync, dwell_ms=dwell or None)
        global llrp_client
        llrp_client = client
        tasks.append(client.run_forever())
    async with http, ws:
        await asyncio.gather(*tasks)


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        sys.exit(0)
