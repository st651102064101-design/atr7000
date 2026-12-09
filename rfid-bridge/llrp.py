"""
Minimal LLRP (EPCglobal Low Level Reader Protocol) client, standard library only.

Connects to the ATR7000 LLRP server (default TLS port 5085, or plain 5084 when
"Enable Secure mode" is off), installs one inventory ROSpec over the chosen
antenna (= beam) ids, and emits one event per tag report with the antenna id,
peak RSSI and timestamp. Tag reports are pushed by the reader per read
(ROReportSpec trigger "upon N tags", N=1), so there is no batching timer.

Message / parameter type numbers were checked against the sllurp source
(llrp_proto.py); TV parameter numbers/lengths are from the LLRP standard and
are verified at runtime (unknown TV parameters are logged, never guessed).
"""
import asyncio
import json
import os
import ssl
import sys
import struct
import time
from datetime import datetime, timezone

# message types
GET_READER_CAPABILITIES, GET_READER_CAPABILITIES_RESPONSE = 1, 11
SET_READER_CONFIG, SET_READER_CONFIG_RESPONSE = 3, 13
GET_READER_CONFIG, GET_READER_CONFIG_RESPONSE = 2, 12
ADD_ROSPEC, ADD_ROSPEC_RESPONSE = 20, 30
DELETE_ROSPEC, DELETE_ROSPEC_RESPONSE = 21, 31
START_ROSPEC, START_ROSPEC_RESPONSE = 22, 32
STOP_ROSPEC, STOP_ROSPEC_RESPONSE = 23, 33
ENABLE_ROSPEC, ENABLE_ROSPEC_RESPONSE = 24, 34
DISABLE_ROSPEC, DISABLE_ROSPEC_RESPONSE = 25, 35
ADD_ACCESSSPEC, ADD_ACCESSSPEC_RESPONSE = 40, 50
DELETE_ACCESSSPEC, DELETE_ACCESSSPEC_RESPONSE = 41, 51
ENABLE_ACCESSSPEC, ENABLE_ACCESSSPEC_RESPONSE = 42, 52
RO_ACCESS_REPORT = 61
KEEPALIVE, KEEPALIVE_ACK = 62, 72
READER_EVENT_NOTIFICATION = 63
ENABLE_EVENTS_AND_REPORTS = 64
CLOSE_CONNECTION = 14
ERROR_MESSAGE = 100

# TLV parameter types
P_ROSPEC, P_ROBOUNDARY, P_START_TRIG, P_STOP_TRIG = 177, 178, 179, 182
P_AISPEC, P_AISTOP, P_INVENTORY = 183, 184, 186
P_ROREPORT, P_TAGSELECTOR, P_TAGREPORT, P_EPCDATA = 237, 238, 240, 241
P_LLRPSTATUS = 287
# access spec (read the TID and user memory banks of every tag that is inventoried)
P_ACCESSSPEC, P_ACCESS_STOP, P_ACCESS_CMD, P_ACCESS_REPORT = 207, 208, 209, 239
P_C1G2_TAGSPEC, P_C1G2_TARGET, P_C1G2_READ, P_C1G2_READ_RESULT = 338, 339, 341, 349
ACCESSSPEC_ID = 1
OP_TID, OP_USER = 1, 2
READ_MEM = os.environ.get("ATR7000_READ_MEM", "1") != "0"     # TID + user memory with every read; ATR7000_READ_MEM=0 turns it off
USER_WORDS = int(os.environ.get("ATR7000_USER_WORDS", "4"))   # user-bank words to read (0 = no user read)
P_GENDEV, P_REGCAP, P_UHFBAND, P_POWERENTRY = 137, 143, 144, 145
P_ANTCFG, P_RFTX = 222, 224
P_ANT_CONFIG, P_C1G2_INV_CMD, P_CUSTOM = 222, 330, 1023
# Zebra (vendor 161) custom parameters, ATR/FX LLRP Custom Extensions guide:
# MotoAntennaConfig subtype 703 contains MotoAntennaStopCondition subtype 704
# (AntennaStopTrigger u8: 0 = Dwell_Time ms, 1 = number of inventory cycles; value u16)
VENDOR_ZEBRA, SUB_ANT_CONFIG, SUB_ANT_STOP = 161, 703, 704

# TV parameter types -> value length (bytes)
TV_LEN = {1: 2, 2: 8, 3: 8, 4: 8, 5: 8, 6: 1, 7: 2, 8: 2, 9: 4, 10: 2,
          11: 2, 12: 2, 13: 12, 14: 2, 15: 2, 16: 4, 17: 2, 18: 4}
TV_ANTENNA, TV_FIRST_UTC, TV_PEAK_RSSI, TV_EPC96, TV_CHANNEL = 1, 2, 6, 13, 7

ROSPEC_ID = 1

from paths import DATA_DIR
SETTINGS = os.path.join(str(DATA_DIR), "reader_settings.json")


RING_ANTS = {60: range(301, 325), 45: range(325, 349), 30: range(349, 373), 15: range(373, 397), 0: range(397, 398)}   # LHCP beams per elevation ring (ATR7000 guide, table 4)
P_MAX = 35.2


def ring_powers(pc, pmax=P_MAX):
    """front-limited power plan: the centre and the 15 deg ring get pc (that is what limits the reach straight ahead), the outer rings
    ramp up to the maximum by 45 deg so the sides keep the widest reach the reader has"""
    return {t: round(pc + (pmax - pc) * min(1.0, t / 45.0), 1) for t in RING_ANTS}


def load_settings():
    try:
        with open(SETTINGS, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def save_settings(**upd):
    """What the user chose on the Manage page (scan beams/dwell, TX power) is kept here and re-applied whenever the
    reader link comes up, so a reader restart or a bridge restart never silently resets it."""
    d = load_settings()
    d.update(upd)
    try:
        tmp = SETTINGS + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f)
        os.replace(tmp, SETTINGS)
    except OSError:
        pass


def remember_power(ants, dbm):
    entries = load_settings().get("power", [])
    if ants is None:
        entries = [{"ants": None, "dbm": dbm}]
    else:
        key = sorted(ants)
        entries = [e for e in entries if e.get("ants") is None or sorted(e["ants"]) != key] + [{"ants": key, "dbm": dbm}]
    save_settings(power=entries)

SUB_TAG_CONTENT, SUB_TAG_PHASE = 708, 709   # MotoTagReportContentSelector / MotoTagPhase
DEBUG_CUSTOM, DEBUG_SEEN = False, []
PHASE_FLAGS = None   # None = off; int = first octet of the 708 flag word (experimental: S bit mask)


def tlv(ptype, body=b""):
    return struct.pack("!HH", ptype, 4 + len(body)) + body


def message(mtype, mid, body=b""):
    return struct.pack("!HII", (1 << 10) | mtype, 10 + len(body), mid) + body


def custom(vendor, subtype, body=b""):
    return tlv(P_CUSTOM, struct.pack("!II", vendor, subtype) + body)


SUB_ANT_QUERY = 710        # MotoAntennaQueryConfig: EnableSLAll, EnableABFlip
QUERY_FLIP = None          # None = off; bytes = encoding of the two booleans (experimental)


P_SINGULATION = 336         # C1G2SingulationControl: Session, TagPopulation, TagTransitTime
RF_MODE = 19              # measured fastest on this reader (M4, 80 kHz BLF): ~36 reads/s vs ~24 default. None = reader default; else UHFC1G2RFModeTable ModeIdentifier sent as C1G2RFControl
SESSION = None             # None = the reader's own default; 0..3 = Gen2 session sent with every antenna
ONLY_EPC = None            # None = read every tag; tuple of up to 4 hex EPCs = Gen2 Select masks so ONLY those tags answer
P_C1G2_FILTER = 331
P_C1G2_MASK = 332


def only_filter():
    """Gen2 Select on the EPC bank so only one tag answers. The ATR7000 rejects (reads nothing for) masks longer than 64 bits, so the
    LAST 8 bytes of the EPC are used - the end of an EPC is what differs between tags. Other tags that share those bytes would still
    answer; the page ignores them. (Measured: several masks do not give a union on this reader - the last one wins - so several
    selected tags are served one after another, see set_only.)"""
    if not ONLY_EPC:
        return b""
    data = bytes.fromhex(ONLY_EPC[0])
    pointer = 0x20 + max(0, len(data) - 8) * 8
    data = data[-8:]
    mask = tlv(P_C1G2_MASK, struct.pack("!BHH", 1 << 6, pointer, len(data) * 8) + data)   # MB=EPC memory (pointer 0x20 = after CRC+PC)
    return tlv(P_C1G2_FILTER, struct.pack("!B", 1 << 6) + mask)                          # T=1: do not truncate


def antenna_config(ant, dwell_ms):
    stop = custom(VENDOR_ZEBRA, SUB_ANT_STOP, struct.pack("!BH", 0, dwell_ms))
    if QUERY_FLIP is not None:
        stop += custom(VENDOR_ZEBRA, SUB_ANT_QUERY, QUERY_FLIP)
    cfg = custom(VENDOR_ZEBRA, SUB_ANT_CONFIG, stop)
    rfc = tlv(335, struct.pack("!HH", RF_MODE, 0)) if RF_MODE is not None else b""
    sing = tlv(P_SINGULATION, struct.pack("!BHI", (SESSION & 3) << 6, 32, 0)) if SESSION is not None else b""
    inv_cmd = tlv(P_C1G2_INV_CMD, struct.pack("!B", 0) + only_filter() + rfc + sing + cfg)
    return tlv(P_ANT_CONFIG, struct.pack("!H", ant) + inv_cmd)


def build_accessspec():
    """AccessSpec: for every tag the inventory singulates, read the TID bank (all words) and the first
    USER_WORDS words of the user bank. Results come back inside the normal tag reports."""
    stop = tlv(P_ACCESS_STOP, struct.pack("!BH", 0, 0))                      # null: never stops
    target = tlv(P_C1G2_TARGET, struct.pack("!BHHH", (1 << 6) | (1 << 5), 0x20, 0, 0))   # EPC bank, empty mask = every tag
    tagspec = tlv(P_C1G2_TAGSPEC, target)
    ops = tlv(P_C1G2_READ, struct.pack("!HIBHH", OP_TID, 0, 2 << 6, 0, 0))   # MB 2 = TID, 0 words = whole bank
    if USER_WORDS > 0:
        ops += tlv(P_C1G2_READ, struct.pack("!HIBHH", OP_USER, 0, 3 << 6, 0, USER_WORDS))   # MB 3 = user
    cmd = tlv(P_ACCESS_CMD, tagspec + ops)
    rep = tlv(P_ACCESS_REPORT, struct.pack("!B", 0))                          # with every RO report
    # id, antenna 0 = all, protocol 1 = EPC Gen2, state 0 = disabled (enabled right after), ROSpec 0 = any
    return tlv(P_ACCESSSPEC, struct.pack("!IHBBI", ACCESSSPEC_ID, 0, 1, 0, 0) + stop + cmd + rep)


def build_rospec(antennas, rospec_id=ROSPEC_ID, dwell_ms=None):
    start = tlv(P_START_TRIG, struct.pack("!B", 1))               # immediate
    stop = tlv(P_STOP_TRIG, struct.pack("!BI", 0, 0))             # null
    boundary = tlv(P_ROBOUNDARY, start + stop)
    ai_stop = tlv(P_AISTOP, struct.pack("!BI", 0, 0))             # null: run until ROSpec stops
    per_ant = b"".join(antenna_config(a, dwell_ms) for a in dict.fromkeys(antennas)) if dwell_ms else b""
    inv = tlv(P_INVENTORY, struct.pack("!HB", 1, 1) + per_ant)    # id 1, EPC Gen2 (+ per-antenna dwell)
    ai = tlv(P_AISPEC, struct.pack("!H", len(antennas))
             + b"".join(struct.pack("!H", a) for a in antennas) + ai_stop + inv)
    flags = (1 << 12) | (1 << 10) | (1 << 9)                      # AntennaID, PeakRSSI, FirstSeenUTC
    sel = tlv(P_TAGSELECTOR, struct.pack("!H", flags))
    extra = custom(VENDOR_ZEBRA, SUB_TAG_CONTENT, bytes([PHASE_FLAGS & 255, 0, 0, 0])) if PHASE_FLAGS is not None else b""
    rep = tlv(P_ROREPORT, struct.pack("!BH", 1, 1) + sel + extra)  # upon N=1 tags
    return tlv(P_ROSPEC, struct.pack("!IBB", rospec_id, 0, 0) + boundary + ai + rep)


SWAP_MIN_S = 6.0   # a reinstall restarts the sweep; swapping faster than ~2 sweeps starves the late beams


def build_plan(base, focus, ring=(), extra_cap=48, ring_rep=2):
    """Antenna order for one sweep. `focus` beams (nearest to the tracked tag) are repeated
    several times through the sweep and `ring` beams (the wider neighbourhood, where the tag
    goes next) a couple of times. The reader visits antennas in list order and accepts repeats,
    so the tag is revisited every ~0.3 s and its neighbourhood every ~1 s, while every other
    beam is still visited once per sweep."""
    bs = set(base)
    focus = [a for a in dict.fromkeys(focus) if a in bs]
    ring = [a for a in dict.fromkeys(ring) if a in bs and a not in focus]
    if not focus and not ring:
        return list(base)
    m = max(2, min(10, extra_cap // max(1, len(focus)))) if focus else ring_rep
    chunks = [base[i * len(base) // m:(i + 1) * len(base) // m] for i in range(m)]
    plan = []
    for i, ch in enumerate(chunks):
        plan += ch + focus
        if ring and i % max(1, m // ring_rep) == 0 and sum(1 for j in range(i + 1) if j % max(1, m // ring_rep) == 0) <= ring_rep:
            plan += ring
    return plan


def parse_params(buf):
    """Yield (ptype, is_tv, value_bytes) for a parameter sequence; stops on unknown TV."""
    i = 0
    n = len(buf)
    while i < n:
        b0 = buf[i]
        if b0 & 0x80:
            t = b0 & 0x7F
            ln = TV_LEN.get(t)
            if ln is None:
                yield (t, True, None)
                return
            yield (t, True, buf[i + 1:i + 1 + ln])
            i += 1 + ln
        else:
            if i + 4 > n:
                return
            t = ((b0 & 0x03) << 8) | buf[i + 1]
            ln = struct.unpack_from("!H", buf, i + 2)[0]
            if ln < 4:
                return
            yield (t, False, buf[i + 4:i + ln])
            i += ln


def parse_report(body, on_unknown=None):
    """RO_ACCESS_REPORT body -> list of dicts (epc, antenna, rssi, ts_us)."""
    out = []
    for t, is_tv, val in parse_params(body):
        if is_tv or t != P_TAGREPORT:
            continue
        rec = {"epc": None, "antenna": None, "rssi": None, "ts": None, "phase": None, "tid": None, "user": None}
        for st, stv, sv in parse_params(val):
            if sv is None:
                if on_unknown:
                    on_unknown(st)
                break
            if stv:
                if st == TV_EPC96:
                    rec["epc"] = sv.hex()
                elif st == TV_ANTENNA:
                    rec["antenna"] = struct.unpack("!H", sv)[0]
                elif st == TV_PEAK_RSSI:
                    rec["rssi"] = struct.unpack("!b", sv)[0]
                elif st == TV_FIRST_UTC:
                    rec["ts"] = struct.unpack("!Q", sv)[0]
            elif st == P_CUSTOM and DEBUG_CUSTOM and len(sv) >= 8 and struct.unpack_from("!I", sv, 4)[0] != SUB_TAG_PHASE:
                k = "sub%d" % struct.unpack_from("!I", sv, 4)[0]
                if k not in DEBUG_SEEN:
                    DEBUG_SEEN.append(k); print("[llrp] other custom param in tag report", k, sv.hex())
            elif st == P_CUSTOM and len(sv) >= 10 and struct.unpack_from("!II", sv)[0] == VENDOR_ZEBRA and struct.unpack_from("!I", sv, 4)[0] == SUB_TAG_PHASE:
                rec["phase"] = struct.unpack_from("!h", sv, 8)[0]
                if DEBUG_CUSTOM and len(DEBUG_SEEN) < 12:
                    DEBUG_SEEN.append(sv.hex()); print("[llrp] phase param raw", sv.hex())
            elif st == P_C1G2_READ_RESULT and len(sv) >= 5:
                result, opid, nwords = struct.unpack_from("!BHH", sv)
                data = sv[5:5 + nwords * 2]
                if result == 0 and data:
                    if opid == OP_TID:
                        rec["tid"] = data.hex()
                    elif opid == OP_USER:
                        rec["user"] = data.hex()
            elif st == P_EPCDATA and len(sv) >= 2:
                bits = struct.unpack_from("!H", sv)[0]
                rec["epc"] = sv[2:2 + (bits + 7) // 8].hex()
        if rec["epc"] is not None:
            out.append(rec)
    return out


def _clean(txt):
    return txt.rstrip(chr(0))


def status_of(body):
    for t, is_tv, val in parse_params(body):
        if not is_tv and t == P_LLRPSTATUS and len(val) >= 4:
            code = struct.unpack_from("!H", val)[0]
            dl = struct.unpack_from("!H", val, 2)[0]
            return code, _clean(val[4:4 + dl].decode("utf-8", "replace"))
    return None, ""


class ReadLog:
    """Every tag read the reader sends, one CSV row each, nothing filtered or averaged.
    Columns (max_rssi / max_phase / reads = running maximum and read count of that tag since the log started): t_ms (bridge clock when the report arrived, ms with 3 decimals), reader_us (the reader's own first-seen UTC time in
    microseconds), batch (reads that came in one RO_ACCESS_REPORT message share it), epc, beam (antenna id), rssi (dBm, the reader
    reports whole dB), phase (deg, when the reader sends it). Rows are buffered and flushed about once a second."""
    HEADER = "t_ms,reader_us,batch,epc,beam,rssi,phase,max_rssi,max_phase,reads\n"

    def __init__(self):
        self.f = None
        self.path = None
        self.rows = 0
        self.batch = 0
        self.flushed = 0.0
        self.mx = {}

    def start(self, path=None):
        if self.f:
            return self.path
        d = os.path.join(str(DATA_DIR), "read_log")
        os.makedirs(d, exist_ok=True)
        self.path = path or os.path.join(d, "reads-%s.csv" % datetime.now().strftime("%Y%m%d-%H%M%S"))
        self.f = open(self.path, "w", encoding="utf-8", buffering=1 << 16)
        self.f.write(self.HEADER)
        self.rows = 0
        self.batch = 0
        self.mx = {}
        return self.path

    def stop(self):
        if self.f:
            try:
                self.f.close()
            finally:
                self.f = None

    def next_batch(self):
        self.batch += 1
        return self.batch

    def write(self, t_ms, reader_us, batch, epc, beam, rssi, phase):
        if not self.f:
            return
        m = self.mx.get(epc)    # running maximum per tag since the log started: [max rssi, max phase, reads]
        if m is None:
            m = self.mx[epc] = [rssi, phase, 0]
        if rssi > m[0]:
            m[0] = rssi
        if phase is not None and (m[1] is None or phase > m[1]):
            m[1] = phase
        m[2] += 1
        self.f.write("%.3f,%s,%d,%s,%d,%s,%s,%s,%s,%d\n" % (t_ms, reader_us if reader_us else "", batch, epc, beam,
                     ("%g" % rssi), ("%g" % phase) if phase is not None else "",
                     "%g" % m[0], ("%g" % m[1]) if m[1] is not None else "", m[2]))
        self.rows += 1
        if t_ms - self.flushed > 1000:
            self.flushed = t_ms
            self.f.flush()

    def status(self):
        return {"on": bool(self.f), "file": self.path, "rows": self.rows}


READ_LOG = ReadLog()


class LlrpClient:
    def __init__(self, host, port, tls, antennas, emit, log=print, dwell_ms=None):
        self.dwell_ms = dwell_ms
        self.host, self.port, self.tls = host, port, tls
        self.antennas, self.emit, self.log = antennas, emit, log
        self.mid = 0
        self.reader = self.writer = None
        self.reports = 0
        self.last_report = 0.0
        self.t_stream = time.time()
        self.base = list(antennas)
        self.focus = ((), ())     # (focus beams, ring beams) currently emphasised in the sweep
        self.want = ((), ())      # requested by the page
        self.last_swap = 0.0
        self.swaps = 0
        self.pending_scan = None   # (ants, session, flip, dwell) requested at run time
        self.epc_reads = {}        # reads per EPC since the bridge started (used by the range calibration)
        self.only_list = []        # tags the page wants (<=4); with more than one the single Select mask rotates through them
        self.only_next = 0
        self.only_t = 0.0
        self.pending_ops = []      # reader management requests from the page (info / power)
        self.q = None              # message queue fed by _pump once streaming
        self.power_table = {}      # index -> dBm
        self.ant_tx = {}           # antenna -> (hop table, channel index, power index)
        self.info = {}
        self.paused = False        # reading stopped from the page (connection stays up)
        self.connected = False     # LLRP session up and streaming
        self.reboot = False        # the reader is being restarted: drop the link and reconnect

    def set_only(self, epc):
        """Read only this tag (hex EPC) or, with None, every tag again. Never saved: a restart always goes back to all tags."""
        global ONLY_EPC
        if isinstance(epc, str):
            epc = (epc,)
        epc = tuple(sorted(set(epc)))[:4] if epc else None
        if (list(epc) if epc else []) == self.only_list:
            return                  # the page repeats the same request every few seconds
        self.only_list = list(epc) if epc else []
        self.only_next = 0
        epc = (self.only_list[0],) if self.only_list else None
        if epc == ONLY_EPC:
            return
        if epc and not ONLY_EPC:
            self._sess_before = SESSION
        ONLY_EPC = epc
        # one tag answering alone: Gen2 session 0 lets it answer on every visit instead of waiting for its flag to reset
        back = getattr(self, "_sess_before", "keep")
        if back == 0:
            back = None             # session 0 is only ever set by this single-tag mode: back to the reader default
        self.pending_scan = (None, 0 if epc else back, None, None)

    def set_scan(self, ants=None, session="keep", flip=None, dwell=None, rfmode="keep"):
        """Change what the reader scans while the bridge keeps running (applied by the read loop):
        ants = list of beam ids, session = None (reader default) or 0..3, flip = A/B flip on/off,
        dwell = ms per beam."""
        self.pending_rf = rfmode
        self.pending_scan = (ants, session, flip, dwell)

    async def _apply_scan(self):
        global SESSION, QUERY_FLIP
        ants, session, flip, dwell = self.pending_scan
        self.pending_scan = None
        self.paused = False        # installing a scan starts reading again
        if ants:
            self.base = list(ants)
            self.antennas = list(ants)
        if session != "keep":
            SESSION = session
        if flip is not None:
            QUERY_FLIP = bytes([0, 1]) if flip else None
        if dwell:
            self.dwell_ms = int(dwell)
        global RF_MODE
        rf = getattr(self, "pending_rf", "keep")
        self.pending_rf = "keep"
        if rf != "keep":
            RF_MODE = rf
        self.want = ((), ())
        ok, why = await self._install(list(self.base))
        self.last_swap = time.time()
        self.focus = ((), ())
        if ok:
            save_settings(scan={"ants": list(self.base), "dwell": self.dwell_ms})
        self.log("[llrp] scan changed: %d beams, session %s, A/B flip %s, dwell %s ms -> %s" % (
            len(self.base), SESSION if SESSION is not None else "default", "on" if QUERY_FLIP else "off", self.dwell_ms, "ok" if ok else "REJECTED " + why))
        self.log("[llrp] rf mode %s" % (RF_MODE if RF_MODE is not None else "default"))
        if not ok:
            RF_MODE = None
            global ONLY_EPC
            ONLY_EPC = None        # never let a rejected filter keep the reader from starting
            SESSION = getattr(self, "_sess_before", None)
            raise RuntimeError("scan change rejected: %s" % why)

    async def _restore(self):
        """re-apply the settings the user chose earlier (after a reader restart or a bridge restart)"""
        st = load_settings()
        try:
            sc = st.get("scan")
            if not (isinstance(sc, dict) and sc.get("ants")):
                # default: all 97 beams (widest coverage, the sides of a side-mounted ATR need the 45/60 deg rings), 15 ms per beam.
                # Narrower sets are faster for the centre only: front-only gave 5.6 reads/s at 7 m vs 1.2 with the full sweep, but loses the sides
                sc = {"ants": list(range(301, 398)), "dwell": 15}
            if isinstance(sc, dict) and isinstance(sc.get("ants"), list) and sc["ants"] and all(isinstance(a, int) and (a in self.ant_tx or 301 <= a <= 397) for a in sc["ants"]):
                dw = sc.get("dwell")
                if (sorted(sc["ants"]) != sorted(self.base)) or (isinstance(dw, int) and 15 <= dw <= 50 and dw != self.dwell_ms):
                    self.base = list(sc["ants"])
                    self.antennas = list(sc["ants"])
                    if isinstance(dw, int) and 15 <= dw <= 50:
                        self.dwell_ms = dw
                    ok, why = await self._install(list(self.base))
                    self.log("[llrp] restored saved scan: %d beams, %s ms -> %s" % (len(self.base), self.dwell_ms, "ok" if ok else "REJECTED " + why))
            # always start at the reader's maximum TX power (longest range); a lower value chosen on the page lasts until the next reconnect
            await self._do_op({"op": "power", "dbm": 99.0, "ants": None, "persist": False})   # nearest table entry = the maximum
            rg = load_settings().get("range")
            if isinstance(rg, dict) and isinstance(rg.get("pc"), (int, float)) and 10 <= rg["pc"] <= P_MAX:
                for t, dbm in ring_powers(float(rg["pc"])).items():
                    if dbm < P_MAX:
                        await self._do_op({"op": "power", "dbm": dbm, "ants": list(RING_ANTS[t]), "persist": False})
                self.log("[llrp] range limit restored: %.1f m straight ahead (centre %.1f dBm)" % (rg.get("d", 0), rg["pc"]))
        except (RuntimeError, ConnectionError, OSError, asyncio.TimeoutError) as ex:
            self.log("[llrp] could not restore saved settings: %s" % ex)

    def request_op(self, op):
        if not self.connected:
            self.emit({"type": "reader_info", "info": {"connected": False}})
            return
        if len(self.pending_ops) < 8:
            self.pending_ops.append(op)

    def expect_reboot(self):
        self.reboot = True

    async def _read_caps(self):
        b = await self._rpc(GET_READER_CAPABILITIES, struct.pack("!B", 0), GET_READER_CAPABILITIES_RESPONSE)
        info = {}
        for t, tv, v in parse_params(b):
            if tv or v is None:
                continue
            if t == P_GENDEV and len(v) >= 14:
                mx, _fl, mfr, model = struct.unpack_from("!HHII", v)
                ln = struct.unpack_from("!H", v, 12)[0]
                info.update(max_antennas=mx, manufacturer_id=mfr, model_id=model, firmware=v[14:14 + ln].decode("utf-8", "replace"))
            elif t == P_REGCAP:
                for t2, tv2, v2 in parse_params(v[4:]):
                    if t2 == P_UHFBAND and not tv2:
                        for t3, tv3, v3 in parse_params(v2):
                            if t3 == 328 and not tv3:
                                modes = []
                                for t4, tv4, v4 in parse_params(v3):
                                    if t4 == 329 and not tv4 and v4 is not None and len(v4) >= 28:
                                        mid, fl, m, flm, smi, bdr, pie, mint, maxt, stept = struct.unpack_from("!IBBBBIIIII", v4)
                                        modes.append({"id": mid, "M": [1, 2, 4, 8][m & 3], "blf_khz": bdr // 1000, "tari_ns": [mint, maxt], "pie": pie})
                                info["rf_modes"] = modes
                            if t3 == P_POWERENTRY and not tv3 and len(v3) >= 4:
                                idx, cdbm = struct.unpack_from("!Hh", v3)
                                self.power_table[idx] = cdbm / 100.0
        if self.power_table:
            info["power_dbm"] = {"min": min(self.power_table.values()), "max": max(self.power_table.values()), "steps": len(self.power_table)}
        return info

    async def _read_tx(self):
        b = await self._rpc(GET_READER_CONFIG, struct.pack("!HBHH", 0, 3, 0, 0), GET_READER_CONFIG_RESPONSE)
        self.ant_tx = {}
        for t, tv, v in parse_params(b):
            if tv or t != P_ANTCFG or v is None or len(v) < 2:
                continue
            ant = struct.unpack_from("!H", v)[0]
            for t2, tv2, v2 in parse_params(v[2:]):
                if not tv2 and t2 == P_RFTX and v2 is not None and len(v2) >= 6:
                    self.ant_tx[ant] = struct.unpack_from("!HHH", v2)

    def _tx_summary(self):
        vals = sorted({self.power_table.get(p[2]) for p in self.ant_tx.values() if self.power_table.get(p[2]) is not None})
        rings = {}
        for t, ants in RING_ANTS.items():
            v = sorted({self.power_table.get(self.ant_tx[a][2]) for a in ants if a in self.ant_tx and self.power_table.get(self.ant_tx[a][2]) is not None})
            if v:
                rings[str(t)] = v[0] if len(v) == 1 else [v[0], v[-1]]
        rg = load_settings().get("range")
        ids = sorted(self.ant_tx)
        ranges = []                       # [[first, last], ...] of consecutive antenna ids the reader has
        for a in ids:
            if ranges and a == ranges[-1][1] + 1:
                ranges[-1][1] = a
            else:
                ranges.append([a, a])
        return {"antennas": len(self.ant_tx), "dbm_values": vals[:6], "rings": rings, "range": rg if isinstance(rg, dict) else None,
                "ant_ranges": ranges}

    async def _pump_for(self, secs):
        """keep serving the reader (tag reports are counted in _handle) for secs seconds"""
        end = time.time() + secs
        while True:
            left = end - time.time()
            if left <= 0:
                return
            try:
                t, mid, b = await asyncio.wait_for(self._get(), left)
            except asyncio.TimeoutError:
                return
            self._handle(t, mid, b)

    async def _range_cal(self, epc, d):
        """Measure, do not assume: with the tag held d metres straight ahead, lower the power of the centre + 15 deg beams one dB at a
        time until the tag is no longer read; the limit is one dB above the last power that still read it (plus 1 dB margin). The outer
        rings stay at the maximum so the sides keep the widest reach."""
        epc = epc.upper()
        prev_only = list(self.only_list)
        step_ev = lambda **k: self.emit(dict({"type": "reader_range"}, **k))
        if not self.power_table or not self.ant_tx:
            self.info.update(await self._read_caps())
            await self._read_tx()
        ants_c = list(RING_ANTS[0]) + list(RING_ANTS[15])
        try:
            self.set_only([epc])
            if self.pending_scan:
                await self._apply_scan()
            await self._do_op({"op": "power", "dbm": 99.0, "ants": None, "persist": False})
            tops = sorted(v for v in self.power_table.values() if v <= P_MAX)
            last_good = None
            dbm = tops[-1]
            while dbm >= 16.0:
                await self._do_op({"op": "power", "dbm": dbm, "ants": ants_c, "persist": False})
                await self._pump_for(0.7)
                n0 = self.epc_reads.get(epc, 0)
                await self._pump_for(2.3)
                n = self.epc_reads.get(epc, 0) - n0
                step_ev(stage="step", dbm=dbm, reads=n)
                if n == 0:
                    break
                last_good = dbm
                dbm = round(dbm - 1.0, 1)
            if last_good is None:
                raise RuntimeError("ไม่พบแท็กนี้แม้ใช้กำลังส่งสูงสุด — โปรดตรวจสอบว่าถือแท็กอยู่ตรงหน้าเครื่องและเลือกแท็กถูกต้อง")
            if last_good <= min(tops) + 0.25:
                for t, p in ring_powers(P_MAX).items():
                    await self._do_op({"op": "power", "dbm": P_MAX, "ants": list(RING_ANTS[t]), "persist": False})
                raise RuntimeError("แท็กนี้ยังถูกอ่านแม้ที่กำลังส่งต่ำสุดของเครื่อง (%.1f dBm) จึงจำกัดระยะด้วยกำลังส่งไม่ได้ที่ตำแหน่งนี้ — โปรดตรวจสอบว่าแท็กอยู่ห่างถึง %.1f ม. จริง หากเป็นเช่นนั้น ให้ใช้ \"ระยะสูงสุดที่แสดง\" ซ่อนแท็กที่ไกลกว่า" % (min(tops), d))
            pc = min(P_MAX, round(last_good + 1.0, 1))
            for t, p in ring_powers(pc).items():
                await self._do_op({"op": "power", "dbm": p, "ants": list(RING_ANTS[t]), "persist": False})
            save_settings(range={"d": d, "pc": pc, "measured_at": time.strftime("%Y-%m-%d %H:%M:%S"), "last_good": last_good})
            self.log("[llrp] range limit: %.1f m straight ahead = centre %.1f dBm (last power that read it %.1f)" % (d, pc, last_good))
            step_ev(stage="done", d=d, pc=pc, last_good=last_good, rings=ring_powers(pc))
        finally:
            self.set_only(prev_only or None)
            if self.pending_scan:
                await self._apply_scan()

    async def _do_op(self, op):
        kind = op.get("op")
        res = {"type": "reader_result", "op": kind, "ok": True, "msg": ""}
        try:
            if kind == "pause":
                b = await self._rpc(STOP_ROSPEC, struct.pack("!I", ROSPEC_ID), STOP_ROSPEC_RESPONSE)
                code, desc = status_of(b)
                if code != 0:
                    raise RuntimeError("reader rejected the stop: %r %s" % (code, desc))
                b = await self._rpc(DISABLE_ROSPEC, struct.pack("!I", ROSPEC_ID), DISABLE_ROSPEC_RESPONSE)
                code, desc = status_of(b)
                if code != 0:
                    raise RuntimeError("reader rejected the disable: %r %s" % (code, desc))
                self.paused = True
                res["msg"] = "หยุดการอ่านแล้ว (ยังเชื่อมต่อ reader อยู่ กด 'เริ่มอ่านต่อ' เพื่อกลับมาอ่าน)"
            elif kind == "resume":
                ok, why = await self._install(list(self.base))
                if not ok:
                    raise RuntimeError("reader rejected the restart: %s" % why)
                self.paused = False
                self.last_swap = time.time()
                res["msg"] = "เริ่มอ่านต่อแล้ว"
            if kind == "range_cal":
                await self._range_cal(op["epc"], float(op["d"]))
            elif kind == "range_clear":
                save_settings(range=None)
                await self._do_op({"op": "power", "dbm": 99.0, "ants": None, "persist": False})
                res["msg"] = "ยกเลิกการจำกัดระยะแล้ว (กำลังส่งสูงสุดทุกลำคลื่น)"
            if kind in ("info", "power", "range_clear", "range_cal"):
                if kind == "power":
                    if not self.power_table or not self.ant_tx:
                        self.info.update(await self._read_caps())
                        await self._read_tx()
                    want = float(op["dbm"])
                    idx = min(self.power_table, key=lambda i: abs(self.power_table[i] - want))
                    targets = [a for a in (op.get("ants") or sorted(self.ant_tx)) if a in self.ant_tx]
                    if not targets:
                        raise RuntimeError("no antennas known to the reader")
                    params = b""
                    for a in targets:
                        hop, ch, _p = self.ant_tx[a]
                        params += tlv(P_ANTCFG, struct.pack("!H", a) + tlv(P_RFTX, struct.pack("!HHH", hop, ch, idx)))
                    b = await self._rpc(SET_READER_CONFIG, struct.pack("!B", 0) + params, SET_READER_CONFIG_RESPONSE)
                    code, desc = status_of(b)
                    if code != 0:
                        raise RuntimeError("reader rejected the power change: %r %s" % (code, desc))
                    res["msg"] = "TX power set to %.1f dBm on %d beams" % (self.power_table[idx], len(targets))
                    if op.get("persist", True):
                        remember_power(None if len(targets) == len(self.ant_tx) else targets, self.power_table[idx])
                    self.log("[llrp] " + res["msg"])
                self.info.update(await self._read_caps())
                await self._read_tx()
                self.info["tx"] = self._tx_summary()
        except (RuntimeError, ValueError, KeyError, asyncio.TimeoutError) as e:
            res["ok"] = False
            res["msg"] = str(e) or type(e).__name__
            self.log("[llrp] op %s failed: %s" % (kind, res["msg"]))
        self.emit(res)
        self.emit({"type": "reader_info", "info": dict(self.info, reads=self.reports, connected=True, paused=self.paused, beams=len(self.base), dwell_ms=self.dwell_ms)})

    def set_focus(self, beams, ring=()):
        """Ask for these beams (and a wider ring) to be scanned more often. Applied by the read loop."""
        ok = set(self.base)
        b = tuple(sorted(a for a in set(beams) if a in ok))[:12]
        r = tuple(sorted(a for a in set(ring) if a in ok and a not in b))[:24]
        self.want = (b, r)

    async def _install_access(self):
        """read TID / user memory with every read; if the reader refuses, carry on with plain inventory"""
        if not READ_MEM:
            return
        try:
            await self._rpc(DELETE_ACCESSSPEC, struct.pack("!I", 0), DELETE_ACCESSSPEC_RESPONSE)
            b = await self._rpc(ADD_ACCESSSPEC, build_accessspec(), ADD_ACCESSSPEC_RESPONSE)
            code, desc = status_of(b)
            self.log("[llrp] ADD_ACCESSSPEC status %r %s" % (code, desc))
            if code != 0:
                self.log("[llrp] TID/user read not available on this reader; inventory only")
                return
            b = await self._rpc(ENABLE_ACCESSSPEC, struct.pack("!I", ACCESSSPEC_ID), ENABLE_ACCESSSPEC_RESPONSE)
            self.log("[llrp] ENABLE_ACCESSSPEC status %r (TID + %d user words)" % (status_of(b), USER_WORDS))
        except (asyncio.TimeoutError, OSError):
            raise
        except Exception as e:
            self.log("[llrp] access spec failed (%s); inventory only" % (e,))

    async def _install(self, antennas):
        b = await self._rpc(DELETE_ROSPEC, struct.pack("!I", 0), DELETE_ROSPEC_RESPONSE)
        b = await self._rpc(ADD_ROSPEC, build_rospec(antennas, dwell_ms=self.dwell_ms), ADD_ROSPEC_RESPONSE)
        code, desc = status_of(b)
        if code != 0:
            return False, "%r %s" % (code, desc)
        await self._rpc(ENABLE_ROSPEC, struct.pack("!I", ROSPEC_ID), ENABLE_ROSPEC_RESPONSE)
        await self._rpc(START_ROSPEC, struct.pack("!I", ROSPEC_ID), START_ROSPEC_RESPONSE)
        return True, ""

    async def _maybe_swap(self):
        if self.want == self.focus or time.time() - self.last_swap < SWAP_MIN_S:
            return
        plan = build_plan(self.base, list(self.want[0]), list(self.want[1]))
        ok, why = await self._install(plan)
        self.last_swap = time.time()
        if ok:
            self.focus = self.want
            self.swaps += 1
            self.log("[llrp] focus scan on %s ring %d (sweep %d entries)" % (list(self.focus[0]) or "none", len(self.focus[1]), len(plan)))
        else:
            self.log("[llrp] focus plan rejected (%s); back to the full sweep" % why)
            self.want = ((), ())
            ok2, why2 = await self._install(list(self.base))
            self.focus = ((), ())
            if not ok2:
                raise RuntimeError("could not restore the full sweep: %s" % why2)

    def _next(self):
        self.mid += 1
        return self.mid

    async def _recv(self):
        h = await self.reader.readexactly(10)
        w0, ln, mid = struct.unpack("!HII", h)
        body = await self.reader.readexactly(ln - 10) if ln > 10 else b""
        return w0 & 0x3FF, mid, body

    def _handle(self, mtype, mid, body):
        if mtype == RO_ACCESS_REPORT:
            now = time.time()
            batch = READ_LOG.next_batch() if READ_LOG.f else 0
            for r in parse_report(body, on_unknown=lambda t: self.log("[llrp] unknown TV parameter %d in tag report" % t)):
                if r["antenna"] is None or r["rssi"] is None:
                    continue
                if READ_LOG.f:
                    READ_LOG.write(now * 1000, r["ts"], batch, r["epc"], r["antenna"], r["rssi"],
                                   round(r["phase"] * 180.0 / 32768.0, 2) if r.get("phase") is not None else None)
                ts = r["ts"]
                iso = (datetime.fromtimestamp(ts / 1e6, timezone.utc).astimezone().isoformat()
                       if ts else datetime.now().astimezone().isoformat())
                self.reports += 1
                self.epc_reads[r["epc"]] = self.epc_reads.get(r["epc"], 0) + 1
                self.last_report = now
                ev = {"type": "tag_read", "epc": r["epc"], "beam_id": r["antenna"],
                      "rssi": float(r["rssi"]), "timestamp": iso,
                      "bridge_ts": round(now * 1000, 3), "via": "llrp"}
                if r.get("phase") is not None:
                    ev["phase"] = round(r["phase"] * 180.0 / 32768.0, 2)   # degrees, -180..180
                if r.get("tid"):
                    ev["tid"] = r["tid"]
                if r.get("user"):
                    ev["user"] = r["user"]
                self.emit(ev)
        elif mtype == KEEPALIVE:
            self.writer.write(message(KEEPALIVE_ACK, mid))
        elif mtype == ERROR_MESSAGE:
            self.log("[llrp] ERROR_MESSAGE: %r" % (status_of(body),))

    async def _get(self):
        """next message: from the pump queue once the stream loop runs, else straight from the socket"""
        if self.q is None:
            return await self._recv()
        item = await self.q.get()
        if isinstance(item, BaseException):
            raise item
        return item

    async def _pump(self):
        try:
            while True:
                self.q.put_nowait(await self._recv())
        except asyncio.CancelledError:
            raise
        except BaseException as e:
            self.q.put_nowait(e)

    async def _rpc(self, mtype, body, expect):
        mid = self._next()
        self.writer.write(message(mtype, mid, body))
        await self.writer.drain()
        while True:
            t, rid, b = await asyncio.wait_for(self._get(), 15)
            if t == expect:
                return b
            self._handle(t, rid, b)

    async def session(self):
        ctx = None
        if self.tls:
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            try:
                ctx.set_ciphers("DEFAULT:@SECLEVEL=0")
            except ssl.SSLError:
                pass
        self.reader, self.writer = await asyncio.wait_for(
            asyncio.open_connection(self.host, self.port, ssl=ctx), 5)
        self.log("[llrp] connected to %s:%d (%s)" % (self.host, self.port, "TLS" if self.tls else "plain"))
        try:
            # the reader announces itself with READER_EVENT_NOTIFICATION
            t, mid, b = await asyncio.wait_for(self._recv(), 10)
            self.log("[llrp] first message type %d" % t)
            b = await self._rpc(DELETE_ROSPEC, struct.pack("!I", 0), DELETE_ROSPEC_RESPONSE)
            self.log("[llrp] DELETE_ROSPEC status %r" % (status_of(b),))
            b = await self._rpc(ADD_ROSPEC, build_rospec(self.antennas, dwell_ms=self.dwell_ms), ADD_ROSPEC_RESPONSE)
            code, desc = status_of(b)
            self.log("[llrp] ADD_ROSPEC status %r %s" % (code, desc))
            if code != 0:
                raise RuntimeError("ADD_ROSPEC rejected: %r %s" % (code, desc))
            b = await self._rpc(ENABLE_ROSPEC, struct.pack("!I", ROSPEC_ID), ENABLE_ROSPEC_RESPONSE)
            self.log("[llrp] ENABLE_ROSPEC status %r" % (status_of(b),))
            b = await self._rpc(START_ROSPEC, struct.pack("!I", ROSPEC_ID), START_ROSPEC_RESPONSE)
            self.log("[llrp] START_ROSPEC status %r" % (status_of(b),))
            await self._install_access()
            self.writer.write(message(ENABLE_EVENTS_AND_REPORTS, self._next()))
            await self.writer.drain()
            self.focus = ((), ())
            self.last_swap = time.time()
            self.log("[llrp] streaming tag reports")
            self.connected = True
            self.t_stream = time.time()
            await self._restore()
            self.emit({"type": "reader_info", "info": dict(self.info, reads=self.reports, connected=True, paused=self.paused, beams=len(self.base), dwell_ms=self.dwell_ms)})
            self.q = asyncio.Queue()
            pump = asyncio.ensure_future(self._pump())
            while True:
                if self.reboot:
                    self.reboot = False
                    raise ConnectionError("reader restarting")
                if not self.paused and not ONLY_EPC and time.time() - max(self.last_report, self.t_stream) > 90:
                    raise ConnectionError("no tag reports for 90 s - reconnecting")
                try:
                    t, mid, b = await asyncio.wait_for(self._get(), 2)
                    self._handle(t, mid, b)
                    await self.writer.drain()
                except asyncio.TimeoutError:
                    pass          # no traffic: still serve page commands (e.g. undo a scan setting that silenced the reader)
                if self.pending_ops:
                    await self._do_op(self.pending_ops.pop(0))
                if len(self.only_list) > 1 and not self.pending_scan and time.time() - self.only_t > 1.2:
                    self.only_t = time.time()
                    self.only_next = (self.only_next + 1) % len(self.only_list)
                    globals()["ONLY_EPC"] = (self.only_list[self.only_next],)
                    self.pending_scan = (None, 0, None, None)
                if self.pending_scan:
                    await self._apply_scan()
                elif self.want != self.focus and not self.paused:
                    await self._maybe_swap()
        finally:
            if self.connected:
                self.emit({"type": "reader_info", "info": {"connected": False}})
            self.connected = False
            if globals()["ONLY_EPC"]:
                globals()["SESSION"] = getattr(self, "_sess_before", None)
            globals()["ONLY_EPC"] = None
            self.only_list = []      # so the page's next request installs the filter again after a reconnect
            self.q = None
            try:
                pump.cancel()
            except NameError:
                pass
            try:
                self.writer.close()
            except Exception:
                pass

    async def run_forever(self):
        """Keep the reader link alive for ever: every failure is logged (rate limited), the wait is 2 s, then 5 s, after repeated
        failures the run-time settings (single-tag filter, session, RF mode, A/B flip) are reset to defaults in case one of them
        is what the reader rejects, and any unexpected exception also leads to a retry instead of ending the task."""
        global ONLY_EPC, SESSION, RF_MODE, QUERY_FLIP
        fails = 0
        last_errno = None
        last_log = 0.0
        while True:
            t0 = time.time()
            try:
                await self.session()
            except asyncio.CancelledError:
                raise
            except Exception as e:      # noqa: BLE001 - the link must never stay down because of an unexpected error type
                fails = 0 if time.time() - t0 > 60 else fails + 1       # it ran for a minute: that was a good link
                last_errno = getattr(e, "errno", None)
                if time.time() - last_log > 30 or fails <= 6:
                    self.log("[llrp] not connected (%s: %s); retry #%d" % (type(e).__name__, e, fails))
                    last_log = time.time()
            else:
                fails = 0
            if fails >= 8 and last_errno in (51, 64, 65):
                # observed: a long-running bridge keeps getting "No route to host" while a fresh process reaches the reader at once
                # (macOS network state of this process). Restart the whole process; the page reconnects by itself.
                self.log("[llrp] %d failures with 'no route to host' - restarting the bridge process" % fails)
                try:
                    sys.stdout.flush()
                finally:
                    os.execv(sys.executable, [sys.executable] + sys.argv)
            if fails >= 3:
                if ONLY_EPC or SESSION is not None or QUERY_FLIP is not None or RF_MODE != 19:
                    self.log("[llrp] %d failures in a row: resetting run-time scan settings to defaults" % fails)
                ONLY_EPC, SESSION, RF_MODE, QUERY_FLIP = None, None, 19, None
                self.only_list = []
            await asyncio.sleep(2 if fails < 3 else 5)
