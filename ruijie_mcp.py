#!/usr/bin/env python3
"""ruijie_mcp.py — MCP server (stdio) untuk switch Ruijie RG-ES226GC-P TOKO.

Transport : stdio, JSON-RPC 2.0 newline-delimited. Stdlib + `curl` (web UI switch
            terbukti menggantung dengan urllib; curl punya -m yang andal).
Kredensial: ~/.ruijie-mcp/env (mode 600) atau env RUIJIE_*.

Dua jalur data
--------------
1. SNMP v2c (utama, cepat, stabil) — aktif setelah SNMP dinyalakan di UI switch
   (System → SNMP). Dipakai untuk: system info, tabel interface, MAC table,
   PoE, VLAN, LLDP. Implementasi SNMP sendiri (stdlib socket), tanpa pymodbus/net-snmp.
2. Web UI lokal (fallback, selalu ada) — lambat, satu sesi, sering menggantung.
   Dipakai untuk: tabel port lengkap (speed/duplex/rate/PoE W/loop/isolation),
   status cloud, MAC forwarding table, DHCP snooping.

Keamanan
--------
- Semua tool READ-ONLY kecuali yang diawali `ruijie_set_` / `ruijie_poe_restart`.
- Tool tulis WAJIB dua langkah: panggil tanpa `confirm_token` → dapat pratinjau +
  token; panggil ulang dengan token (berlaku 5 menit) baru dieksekusi.
- Guard: menolak mematikan port uplink (24) dan menolak mematikan SEMUA port
  (switch jadi tidak bisa dikelola) kecuali `force=true`.

Dipakai Hermes:
  hermes mcp add ruijie --command ~/.local/bin/ruijie-mcp-launch.sh
"""
import hashlib
import json
import os
import re
import socket
import subprocess
import sys
import time

PROTOCOL_VERSION = "2024-11-05"
SERVER_NAME = "ruijie-mcp"
SERVER_VERSION = "1.0.0"

ENVF = os.path.expanduser("~/.ruijie-mcp/env")
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/120 Safari/537.36"

# port uplink ke MikroTik — jangan dimatikan tanpa force
UPLINK_PORT = 24
# token konfirmasi tool tulis
PENDING = {}
TOKEN_TTL = 300


# ─────────────────────────────────────────────────────────────────────────────
# Konfigurasi
# ─────────────────────────────────────────────────────────────────────────────
def _load_env():
    cfg = {}
    try:
        with open(ENVF) as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                cfg[k.strip()] = v.strip().strip('"').strip("'")
    except OSError:
        pass
    for k in ("RUIJIE_HOST", "RUIJIE_USER", "RUIJIE_PASS",
              "RUIJIE_SNMP_COMMUNITY", "RUIJIE_SNMP_HOST", "RUIJIE_SNMP_PORT"):
        if os.environ.get(k):
            cfg[k] = os.environ[k]
    return cfg


CFG = _load_env()
HOST = CFG.get("RUIJIE_HOST", "http://192.168.1.1").rstrip("/")
USER = CFG.get("RUIJIE_USER", "admin")
PASS = CFG.get("RUIJIE_PASS", "")
SNMP_HOST = CFG.get("RUIJIE_SNMP_HOST") or HOST.split("//")[-1].split(":")[0]
SNMP_PORT = int(CFG.get("RUIJIE_SNMP_PORT", "161"))
SNMP_COMM = CFG.get("RUIJIE_SNMP_COMMUNITY", "public")


# ─────────────────────────────────────────────────────────────────────────────
# Web UI switch (curl)
# ─────────────────────────────────────────────────────────────────────────────
JAR = "/tmp/ruijie_mcp_cookies.txt"


def _curl(args, timeout):
    """Jalankan curl; kembalikan stdout string. '__TIMEOUT__' kalau lewat batas."""
    try:
        p = subprocess.run(["curl"] + args, capture_output=True, timeout=timeout + 5)
        return p.stdout.decode("utf-8", "replace")
    except subprocess.TimeoutExpired:
        return "__TIMEOUT__"
    except FileNotFoundError:
        return "__NOCURL__"


def _login():
    md5 = hashlib.md5(PASS.encode()).hexdigest()
    return _curl(["-s", "-m", "6", "-c", JAR, "-X", "POST", "-d", f"passwd={md5}",
                  "-H", f"Referer: {HOST}/", "-A", UA, f"{HOST}/index.cgi"], 6)


def _get_page(path, t=10):
    """Login lalu GET satu halaman. Retry 3x (switch sering menggantung)."""
    best = ""
    for _ in range(3):
        _login()
        out = _curl(["-s", "-m", str(t), "-b", JAR, "-A", UA,
                     "-H", "Connection: close", "-H", f"Referer: {HOST}/",
                     f"{HOST}/{path}"], t)
        if out and out not in ("__TIMEOUT__", "__NOCURL__") and len(out) > len(best):
            best = out
        if best.strip().startswith(("{", "[")):
            break
    return best


def _post(path, data, t=10):
    """POST form ke switch (dipakai tool tulis)."""
    _login()
    args = ["-s", "-m", str(t), "-b", JAR, "-A", UA, "-H", "Connection: close",
            "-H", f"Referer: {HOST}/", "-X", "POST"]
    for k, v in data.items():
        if isinstance(v, (list, tuple)):
            for item in v:
                args += ["-d", f"{k}={item}"]
        else:
            args += ["-d", f"{k}={v}"]
    return _curl(args + [f"{HOST}/{path}"], t)


def _json_page(path, t=10):
    """GET halaman yang mengembalikan JSON; return dict atau {'__err__': ...}."""
    out = _get_page(path, t)
    if out in ("__TIMEOUT__", "__NOCURL__"):
        return {"__err__": out}
    out = out.strip()
    if not out:
        return {"__err__": "respons kosong (switch tidak menjawab)"}
    try:
        return json.loads(out)
    except json.JSONDecodeError:
        return {"__err__": f"bukan JSON: {out[:120]!r}"}


# ─────────────────────────────────────────────────────────────────────────────
# Parser home.cgi (tabel 26 port + info sistem)
# ─────────────────────────────────────────────────────────────────────────────
SPEED_MAP = {"3": "Auto", "0": "10M", "1": "100M", "2": "1000M"}
DUPLEX_MAP = {"2": "Auto", "0": "Half", "1": "Full"}


def _selected_option(row, ctrl_id):
    """Nilai <option ... selected> di dalam <select id="ctrl_id">."""
    m = re.search(r'<select[^>]*id="%s"[^>]*>(.*?)</select>' % re.escape(ctrl_id), row, re.S)
    if not m:
        return None
    sel = re.search(r'<option[^>]*value="([^"]*)"[^>]*selected', m.group(1))
    return sel.group(1) if sel else None


def parse_ports(html):
    """Parse tabel port home.cgi → list dict per port."""
    ports = []
    for row in re.findall(r"<tr>(.*?)</tr>", html, re.S):
        m = re.match(r"\s*<td>\s*Port\s+(\d+)\s*</td>", row)
        if not m:
            continue
        num = int(m.group(1))
        idx = num - 1  # DOM id 0-based
        enabled = _selected_option(row, f"enable_{idx}")
        # sisa sel setelah select
        cells = re.findall(r"<td[^>]*>(.*?)</td>", row, re.S)
        txt = [re.sub(r"\s+", " ", re.sub(r"<[^>]+>", "", c)).strip() for c in cells]
        # sel yang bukan select: cari pola rate / status / poe
        rate = next((c for c in txt if re.fullmatch(r"\d+/\d+", c)), None)
        poe = next((c for c in txt if re.fullmatch(r"[\d.]+W", c)), None)
        actual = next((c for c in txt if c in ("Disconnected",) or re.fullmatch(r"\d+M/(Full|Half) Duplex", c)), None)
        loop = "Abnormal" if "Abnormal" in txt else "Normal"
        iso = "Isolated" if any(c == "Isolated" for c in txt) else "Unisolated"
        rx = tx = None
        if rate:
            rx, tx = rate.split("/")
        ports.append({
            "port": num,
            "enabled": enabled == "1",
            "speed_cfg": SPEED_MAP.get(_selected_option(row, f"speed_{idx}") or "", "?"),
            "duplex_cfg": DUPLEX_MAP.get(_selected_option(row, f"duplex_{idx}") or "", "?"),
            "link": actual or "?",
            "up": bool(actual and actual != "Disconnected"),
            "rx_kbps": rx,
            "tx_kbps": tx,
            "poe_watt": poe,
            "loop": loop,
            "isolation": iso,
        })
    return ports


def parse_sysinfo(html):
    """Ambil Model / Firmware / MAC / SN / IP / Uptime / Cloud dari home.cgi."""
    flat = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", re.sub(r"<rj>.*?</rj>", "", html, flags=re.S)))
    out = {}
    for key, pat in (
        ("model", r"Model:\s*([\w\-]+)"),
        ("firmware", r"Firmware Version:\s*([^\s]+)"),
        ("mac", r"MAC Address:\s*([0-9A-Fa-f:]{17})"),
        ("serial", r"SN:\s*(\S+)"),
        ("ip", r"IP Address:\s*([\d.]+)"),
        ("uptime", r"Uptime:\s*([\d:\-]+)"),
        ("cloud_status", r"Cloud Status:\s*(\w+)"),
        ("hostname", r"Hostname:\s*([\w\-.]+)"),
    ):
        m = re.search(pat, flat)
        if m:
            out[key] = m.group(1)
    return out


def parse_info(html):
    """Ambil detail dari info.cgi (Hostname, submask, gateway, DNS, tanggal FW, HW)."""
    flat = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", re.sub(r"<rj>.*?</rj>", "", html, flags=re.S)))
    out = {}
    for key, pat in (
        ("hostname", r"Hostname\s+([\w\-.]+)"),
        ("model", r"Model\s+([\w\-]+)"),
        ("mac", r"MAC Address\s+([0-9A-Fa-f:]{17})"),
        ("ip", r"IP Address\s+([\d.]+)"),
        ("submask", r"Submask\s+([\d.]+)"),
        ("gateway", r"Gateway\s+([\d.]+)"),
        ("dns", r"DNS\s+([\d.]+)"),
        ("serial", r"SN\s+(\S+)"),
        ("firmware", r"Firmware Version\s+(\S+)"),
        ("fw_date", r"Firmware Date\s+([A-Za-z]{3}\s+\d{1,2}\s+\d{4})"),
        ("hw_version", r"Hardware Version\s+([\d.]+)"),
    ):
        m = re.search(pat, flat)
        if m:
            out[key] = m.group(1)
    return out


# ─────────────────────────────────────────────────────────────────────────────
# SNMP v2c minimal (stdlib) — GET & GETNEXT
# ─────────────────────────────────────────────────────────────────────────────
def _oid_enc(oid):
    parts = [int(x) for x in oid.strip(".").split(".")]
    out = bytes([40 * parts[0] + parts[1]])
    for p in parts[2:]:
        if p < 128:
            out += bytes([p])
        else:
            b = []
            while p:
                b.insert(0, p & 0x7F)
                p >>= 7
            out += bytes([x | 0x80 for x in b[:-1]] + [b[-1]])
    return out


def _tlv(t, v):
    n = len(v)
    if n < 128:
        return bytes([t, n]) + v
    if n < 256:
        return bytes([t, 0x81, n]) + v
    return bytes([t, 0x82, (n >> 8) & 0xFF, n & 0xFF]) + v


def _int(v):
    if v == 0:
        return b"\x00"
    b = []
    while v:
        b.insert(0, v & 0xFF)
        v >>= 8
    if b[0] & 0x80:
        b.insert(0, 0)
    return bytes(b)


def _tlv_parse(data, i):
    t = data[i]
    i += 1
    ln = data[i]
    i += 1
    if ln & 0x80:
        n = ln & 0x7F
        ln = 0
        for _ in range(n):
            ln = (ln << 8) | data[i]
            i += 1
    return t, data[i:i + ln], i + ln


def _oid_dec(b):
    if not b:
        return ""
    first = b[0]
    parts = [first // 40, first % 40]
    val = 0
    for byte in b[1:]:
        val = (val << 7) | (byte & 0x7F)
        if not byte & 0x80:
            parts.append(val)
            val = 0
    return ".".join(str(p) for p in parts)


def _val_dec(t, b):
    if t == 0x02 or t == 0x0A:
        n = int.from_bytes(b, "big", signed=True)
        return n
    if t == 0x04:
        return b.decode("utf-8", "replace")
    if t == 0x06:
        return _oid_dec(b)
    if t == 0x05:
        return None
    if t == 0x40:
        return ".".join(str(x) for x in b)
    if t in (0x41, 0x42, 0x43, 0x46):
        n = int.from_bytes(b, "big")
        if t == 0x43:  # timeticks → detik
            return n // 100
        return n
    return b.hex()


def _snmp_pdu(pdu_tag, oids, reqid=None):
    reqid = reqid if reqid is not None else int(time.time() * 1000) & 0x7FFFFFFF
    vbs = b""
    for oid in oids:
        vbs += _tlv(0x30, _tlv(0x06, _oid_enc(oid)) + _tlv(0x05, b""))
    pdu = _tlv(pdu_tag, _tlv(0x02, _int(reqid)) + _tlv(0x02, b"\x00") + _tlv(0x02, b"\x00") + _tlv(0x30, vbs))
    return _tlv(0x30, _tlv(0x02, b"\x01") + _tlv(0x04, SNMP_COMM.encode()) + pdu)


def snmp_request(oids, pdu_tag=0xA0, timeout=4):
    """Kirim GET/GETNEXT. Return (list[(oid, value)], error_str)."""
    pkt = _snmp_pdu(pdu_tag, oids)
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    s.settimeout(timeout)
    try:
        s.sendto(pkt, (SNMP_HOST, SNMP_PORT))
        data, _ = s.recvfrom(65535)
    except socket.timeout:
        return [], (f"timeout SNMP ke {SNMP_HOST}:{SNMP_PORT} (community={SNMP_COMM!r}) — "
                    "SNMP mungkin belum dinyalakan di UI switch, atau community salah")
    except OSError as e:
        return [], f"error SNMP: {type(e).__name__}: {e}"
    finally:
        s.close()
    try:
        _, msg, _ = _tlv_parse(data, 0)
        _, _, i = _tlv_parse(msg, 0)          # version
        _, _, i = _tlv_parse(msg, i)          # community
        _, pdu, _ = _tlv_parse(msg, i)
        _, _, j = _tlv_parse(pdu, 0)          # request-id
        _, err, j = _tlv_parse(pdu, j)        # error-status
        errstat = int.from_bytes(err, "big", signed=True) if err else 0
        _, _, j = _tlv_parse(pdu, j)          # error-index
        _, vbl, _ = _tlv_parse(pdu, j)
        out = []
        k = 0
        while k < len(vbl):
            _, vb, k = _tlv_parse(vbl, k)
            _, o, m = _tlv_parse(vb, 0)
            t, v, _ = _tlv_parse(vb, m)
            out.append((_oid_dec(o), _val_dec(t, v)))
        if errstat:
            return [], f"SNMP error-status={errstat} (noSuchName? community/oid salah)"
        return out, None
    except Exception as e:
        return [], f"gagal parse balasan SNMP: {type(e).__name__}: {e}"


def snmp_walk(base, max_rows=300, timeout=4):
    """GETNEXT walk dari sebuah subtree OID."""
    rows, err = [], None
    cur = base
    for _ in range(max_rows):
        res, e = snmp_request([cur], pdu_tag=0xA1, timeout=timeout)
        if e:
            err = e
            break
        if not res:
            break
        oid, val = res[0]
        if not (oid == base or oid.startswith(base + ".")):
            break
        if val is None:
            break
        rows.append((oid, val))
        cur = oid
    return rows, err


# ─────────────────────────────────────────────────────────────────────────────
# Tool: baca
# ─────────────────────────────────────────────────────────────────────────────
def t_health(_):
    lines = [f"ruijie-mcp {SERVER_VERSION} → {HOST} (user={USER})"]
    if not PASS:
        lines.append("❌ RUIJIE_PASS kosong — isi ~/.ruijie-mcp/env")
    page = _get_page("home.cgi")
    if page in ("__TIMEOUT__", "__NOCURL__"):
        lines.append(f"🔴 Web UI TIDAK merespons ({page})")
    elif len(page) < 500:
        lines.append(f"🔴 Web UI balas {len(page)} byte (login gagal / sesi ditolak?)")
    else:
        info = parse_sysinfo(page)
        lines.append(f"✅ Web UI OK ({len(page)} byte) · {info.get('model','?')} · "
                     f"FW {info.get('firmware','?')} · cloud={info.get('cloud_status','?')}")
    res, err = snmp_request(["1.3.6.1.2.1.1.1.0"])
    if err:
        lines.append("ℹ️ SNMP: tidak tersedia. **Model/firmware ini tidak punya SNMP sama sekali** — "
                     "menu UI (index.cgi, 48 KB) nol kemunculan 'snmp', semua endpoint snmp*.cgi = 2 byte, "
                     "udp/161-162-1161 diam. Bukan 'belum dinyalakan', memang tidak ada fiturnya. "
                     "Semua data tetap didapat lewat Web UI.")
    else:
        lines.append(f"✅ SNMP OK (community={SNMP_COMM!r}) → {res[0][1] if res else '?'}")
    return "\n".join(lines)


def t_system_info(_):
    """Utamakan SNMP; lengkapi dengan web UI."""
    out = []
    res, err = snmp_request(["1.3.6.1.2.1.1.1.0", "1.3.6.1.2.1.1.5.0",
                             "1.3.6.1.2.1.1.3.0", "1.3.6.1.2.1.1.6.0"])
    if not err and res:
        m = {o: v for o, v in res}
        out.append("=== via SNMP ===")
        out.append(f"descr    : {m.get('1.3.6.1.2.1.1.1.0')}")
        out.append(f"name     : {m.get('1.3.6.1.2.1.1.5.0')}")
        up = m.get("1.3.6.1.2.1.1.3.0")
        if isinstance(up, int):
            d, r = divmod(up, 86400)
            h, r = divmod(r, 3600)
            out.append(f"uptime   : {d}d {h}h {r % 60}m")
        out.append(f"location : {m.get('1.3.6.1.2.1.1.6.0')}")
    else:
        out.append("ℹ️ SNMP tidak tersedia di model/firmware ini (fiturnya tidak ada, bukan cuma mati).")
    page = _get_page("home.cgi")
    if page not in ("__TIMEOUT__", "__NOCURL__") and len(page) > 500:
        info = parse_sysinfo(page)
        out.append("")
        out.append("=== via Web UI (home.cgi) ===")
        for k in ("model", "firmware", "mac", "serial", "ip", "uptime", "cloud_status"):
            if info.get(k):
                out.append(f"{k:13}: {info[k]}")
    ipage = _get_page("info.cgi")
    if ipage not in ("__TIMEOUT__", "__NOCURL__") and len(ipage) > 500:
        det = parse_info(ipage)
        out.append("")
        out.append("=== detail (info.cgi) ===")
        for k in ("hostname", "submask", "gateway", "dns", "fw_date", "hw_version"):
            if det.get(k):
                out.append(f"{k:13}: {det[k]}")
    return "\n".join(out)


def t_ports(_):
    page = _get_page("home.cgi")
    if page in ("__TIMEOUT__", "__NOCURL__") or len(page) < 500:
        return f"❌ Web UI tidak memberi data port ({len(page)} byte). Coba lagi / cek login."
    ports = parse_ports(page)
    if not ports:
        return "❌ Tabel port tidak terbaca dari home.cgi (struktur UI berubah?)"
    up = [p for p in ports if p["up"]]
    lines = [f"Port switch RG-ES226GC-P — {len(up)}/{len(ports)} UP "
             f"(PoE aktif: {len([p for p in ports if p['poe_watt']])})", ""]
    lines.append(f"{'Port':<5}{'Link':<22}{'Speed':<7}{'Duplex':<7}{'Rx/Tx kbps':<16}{'PoE':<8}{'Loop':<9}Iso")
    for p in ports:
        lines.append(f"{p['port']:<5}{p['link']:<22}{p['speed_cfg']:<7}{p['duplex_cfg']:<7}"
                     f"{(p['rx_kbps'] or '-'):>7}/{(p['tx_kbps'] or '-'):<7}"
                     f"{(p['poe_watt'] or '--'):<8}{p['loop']:<9}{p['isolation']}")
    return "\n".join(lines)


def t_poe(_):
    page = _get_page("home.cgi")
    if page in ("__TIMEOUT__", "__NOCURL__") or len(page) < 500:
        return f"❌ Web UI tidak memberi data PoE ({len(page)} byte)."
    ports = [p for p in parse_ports(page) if p["poe_watt"]]
    if not ports:
        return "Tidak ada port yang sedang menyuplai PoE (atau data tidak terbaca)."
    tot = 0.0
    lines = [f"PoE aktif di {len(ports)} port:", ""]
    for p in ports:
        w = float(p["poe_watt"].rstrip("W"))
        tot += w
        lines.append(f"  Port {p['port']:<3} {p['poe_watt']:>7}  link={p['link']}")
    lines.append("")
    lines.append(f"Total daya PoE: {tot:.1f} W")
    return "\n".join(lines)


def t_mac_table(_):
    d = _json_page("mac.cgi?page=fwd_tbl_json")
    if "__err__" in d:
        return f"❌ MAC table gagal: {d['__err__']}"
    rows = d.get("data") or []
    lines = [f"MAC forwarding table: {len(rows)} entri (total={d.get('total')})", ""]
    by_port = {}
    for r in rows:
        by_port.setdefault(str(r.get("port")), []).append(r.get("mac"))
    for port in sorted(by_port, key=lambda x: int(x) if x.isdigit() else 999):
        lines.append(f"  Port {port:>3}: {', '.join(by_port[port])}")
    return "\n".join(lines)


def t_dhcp_snooping(_):
    d = _json_page("rest_get_dhcp_server_info.cgi")
    if "__err__" in d:
        return f"❌ DHCP snooping gagal: {d['__err__']}"
    rows = d.get("data") or []
    lines = [f"DHCP snooping (server terdeteksi): {len(rows)} entri", ""]
    for r in rows:
        mac = str(r.get("mac", "")).replace(".", ":").upper()
        lines.append(f"  port {r.get('port'):>3}  {r.get('ip'):<16} {mac}")
    return "\n".join(lines)


def t_cloud_status(_):
    page = _get_page("cloud.cgi")
    if page in ("__TIMEOUT__", "__NOCURL__"):
        return f"❌ cloud.cgi tidak merespons ({page})"
    flat = re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", page))
    m = re.search(r"Cloud Status\s+(\w+)", flat)
    ipm = re.search(r"Domain IP\s+([\d.]+)", flat)
    dm = re.search(r"url\.value\s*=\s*'([^']+)'", page)
    return ("Status cloud switch:\n"
            f"  Cloud Status : {m.group(1) if m else 'tidak terbaca'}\n"
            f"  Domain IP    : {ipm.group(1) if ipm else '-'}\n"
            f"  Server       : {dm.group(1) if dm else '-'}")


def t_snmp_get(a):
    oids = a.get("oids") or ([a["oid"]] if a.get("oid") else [])
    if not oids:
        return "❌ sertakan `oid` (string) atau `oids` (array)"
    res, err = snmp_request(oids)
    if err:
        return f"❌ {err}"
    return "\n".join(f"{o} = {v!r}" for o, v in res)


def t_snmp_walk(a):
    base = a.get("oid") or "1.3.6.1.2.1.1"
    rows, err = snmp_walk(base, max_rows=int(a.get("max_rows", 100)))
    if err and not rows:
        return f"❌ {err}"
    if not rows:
        return f"(kosong) — tidak ada OID di bawah {base}"
    out = [f"walk {base} → {len(rows)} baris", ""]
    out += [f"{o} = {v!r}" for o, v in rows]
    if err:
        out.append(f"(berhenti: {err})")
    return "\n".join(out)


# ─────────────────────────────────────────────────────────────────────────────
# Tool: tulis (dua langkah + guard)
# ─────────────────────────────────────────────────────────────────────────────
def _new_token(action, args):
    tok = hashlib.sha256(os.urandom(16)).hexdigest()[:12]
    PENDING[tok] = (action, args, time.time() + TOKEN_TTL)
    return tok


def _check_token(tok, action):
    rec = PENDING.get(tok)
    if not rec:
        return "❌ token tidak dikenal / sudah dipakai. Ulangi tanpa confirm_token."
    act, args, exp = rec
    if time.time() > exp:
        PENDING.pop(tok, None)
        return "❌ token kedaluwarsa (>5 menit). Ulangi tanpa confirm_token."
    if act != action:
        return f"❌ token ini untuk aksi {act!r}, bukan {action!r}."
    PENDING.pop(tok, None)
    return None


def t_port_set_state(a):
    port = int(a["port"])
    enable = bool(a.get("enable", True))
    force = bool(a.get("force", False))
    tok = a.get("confirm_token")

    if not 1 <= port <= 26:
        return "❌ port harus 1..26"
    if not enable and port == UPLINK_PORT and not force:
        return (f"🛑 DITOLAK: port {UPLINK_PORT} adalah UPLINK ke MikroTik. "
                "Mematikannya memutus seluruh toko. Pakai force=true kalau benar-benar sadar.")
    if not enable and not force:
        page = _get_page("home.cgi")
        if page not in ("__TIMEOUT__", "__NOCURL__"):
            up = [p["port"] for p in parse_ports(page) if p["up"]]
            if len(up) <= 1 and port in up:
                return ("🛑 DITOLAK: ini satu-satunya port yang masih UP — "
                        "mematikannya membuat switch tak bisa dikelola. Pakai force=true kalau sadar.")

    target = "AKTIFKAN" if enable else "MATIKAN"
    if not tok:
        return (f"⚠️ PRATINJAU (belum dieksekusi)\n"
                f"  aksi : {target} port {port}\n"
                f"  via  : POST port.cgi (cmd=static)\n"
                f"  catatan: PoE TIDAK terpengaruh shutdown port.\n\n"
                f"Untuk eksekusi, panggil ulang dengan confirm_token=\"{_new_token('port_set_state', a)}\"")

    bad = _check_token(tok, "port_set_state")
    if bad:
        return bad

    # ambil konfigurasi speed/duplex/flow saat ini supaya tidak berubah
    page = _get_page("home.cgi")
    cur = {"speed": "3", "duplex": "2", "flow": "0"}
    for p in parse_ports(page):
        if p["port"] == port:
            rev_s = {v: k for k, v in SPEED_MAP.items()}
            rev_d = {v: k for k, v in DUPLEX_MAP.items()}
            cur["speed"] = rev_s.get(p["speed_cfg"], "3")
            cur["duplex"] = rev_d.get(p["duplex_cfg"], "2")
            break
    out = _post("port.cgi", {"state": "1" if enable else "0", "flow": cur["flow"],
                             "duplex": cur["duplex"], "speed": cur["speed"],
                             "portid": [port - 1], "cmd": "static"})
    if out in ("__TIMEOUT__", "__NOCURL__"):
        return f"🟡 perintah terkirim tapi balasan timeout ({out}) — verifikasi dengan ruijie_ports"
    return (f"✅ {target} port {port} dikirim (speed={cur['speed']}, duplex={cur['duplex']}).\n"
            f"Verifikasi dengan tool `ruijie_ports`.\nbalasan: {out[:200]!r}")


def t_poe_restart(a):
    port = int(a["port"])
    tok = a.get("confirm_token")
    if not 1 <= port <= 26:
        return "❌ port harus 1..26"
    if not tok:
        return (f"⚠️ PRATINJAU (belum dieksekusi)\n"
                f"  aksi : RESTART PoE port {port} (power-cycle perangkat)\n"
                f"  via  : POST home.cgi (cmd=poe_restart)\n"
                f"  dampak: perangkat di port itu (kamera/AP) mati ~10-30 detik.\n\n"
                f"Untuk eksekusi, panggil ulang dengan confirm_token=\"{_new_token('poe_restart', a)}\"")
    bad = _check_token(tok, "poe_restart")
    if bad:
        return bad
    out = _post("home.cgi", {"portid": port - 1, "cmd": "poe_restart"})
    if out in ("__TIMEOUT__", "__NOCURL__"):
        return f"🟡 perintah terkirim tapi balasan timeout ({out}) — cek ruijie_poe"
    return f"✅ restart PoE port {port} dikirim. Perangkat akan power-cycle.\nbalasan: {out[:200]!r}"


# ─────────────────────────────────────────────────────────────────────────────
# MCP: definisi tool & dispatch
# ─────────────────────────────────────────────────────────────────────────────
def t_poe_watchdog(_):
    """Baca status watchdog PoE dan interval (GET poe.cgi, read-only)."""
    page = _get_page("poe.cgi")
    if page in ("__TIMEOUT__", "__NOCURL__") or len(page) < 500:
        return f"❌ Halaman PoE tidak terbaca ({len(page)} byte)."
    m_on = re.search(r'<input[^>]*id="pd"[^>]*>', page)
    m_iv = re.search(r'id="poeInterval"', page) and re.search(r'name="poeinterval"[^>]*value="(\d+)"', page)
    enabled = bool(m_on and "checked" in m_on.group(0))
    interval = m_iv.group(1) if m_iv else "?"
    return f"PoE watchdog: {'aktif' if enabled else 'nonaktif'}, interval {interval} detik (rentang 90-1800)."


def t_poe_forced(_):
    """Baca status Non-Standard (Forced PoE) per port dari baris tabel PoE (read-only)."""
    page = _get_page("poe.cgi")
    if page in ("__TIMEOUT__", "__NOCURL__") or len(page) < 500:
        return f"❌ Halaman PoE tidak terbaca ({len(page)} byte)."
    lines = []
    for row in re.findall(r"<tr>(.*?)</tr>", page, re.S):
        m = re.search(r"Port\s+(\d+)", row)
        if not m:
            continue
        num = int(m.group(1))
        ns = re.search(r'<input[^>]*type="checkbox"[^>]*id="button_\d+"[^>]*', row)
        lines.append(f"Port {num}: Non-Standard={'on' if ns and 'checked' in ns.group(0) else 'off'}")
    if not lines:
        return "❌ Baris port PoE tidak terbaca."
    return "\n".join(lines)


# ─── Tool tulis: plan → apply (dua langkah, token sekali pakai) ───────────────
_WD_RANGE = (90, 1800)


def _read_watchdog():
    page = _get_page("poe.cgi")
    if page in ("__TIMEOUT__", "__NOCURL__") or len(page) < 500:
        return None, None
    m_on = re.search(r'<input[^>]*id="pd"[^>]*>', page)
    m_iv = re.search(r'name="poeinterval"[^>]*value="(\d+)"', page)
    return bool(m_on and "checked" in m_on.group(0)), (int(m_iv.group(1)) if m_iv else None)


def t_poe_watchdog_plan(a):
    enabled = bool(a["enabled"])
    interval = int(a.get("interval", 300))
    if not (_WD_RANGE[0] <= interval <= _WD_RANGE[1]):
        return f"❌ interval harus {_WD_RANGE[0]}..{_WD_RANGE[1]} detik."
    cur_on, cur_iv = _read_watchdog()
    if cur_on is None:
        return "❌ Tidak bisa membaca status watchdog sekarang. Plan dibatalkan."
    tok = _new_token("poe_watchdog", {"enabled": enabled, "interval": interval})
    return (f"⚠️ PRATINJAU (belum dieksekusi)\n"
            f"  aksi : watchdog PoE {'aktif' if enabled else 'nonaktif'}, interval {interval} detik\n"
            f"  nilai lama: {'aktif' if cur_on else 'nonaktif'}, interval {cur_iv} detik\n"
            f"  via  : POST post_poe_watchdog.cgi (poe_wd_button, poe_interval)\n"
            f"  risiko: RENDAH. Watchdog hanya ping-reboot perangkat yang tidak merespons.\n"
            f"  rollback: jalankan ruijie_poe_watchdog_plan enabled={str(cur_on).lower()} interval={cur_iv}, lalu apply.\n\n"
            f"Untuk eksekusi, panggil ruijie_poe_watchdog_apply dengan confirm_token=\"{tok}\"")


def t_poe_watchdog_apply(a):
    tok = a.get("confirm_token")
    if not tok:
        return "❌ butuh confirm_token dari ruijie_poe_watchdog_plan."
    rec = PENDING.get(tok)
    bad = _check_token(tok, "poe_watchdog")
    if bad:
        return bad
    PENDING.pop(tok, None)  # token sekali pakai
    args = rec[1]
    out = _post("post_poe_watchdog.cgi", {"poe_wd_button": 1 if args["enabled"] else 0,
                                          "poe_interval": args["interval"]})
    if out in ("__TIMEOUT__", "__NOCURL__"):
        return f"🟡 perintah terkirim tapi balasan timeout ({out}). Cek ruijie_poe_watchdog."
    return f"✅ watchdog dikirim. balasan: {out[:200]!r}. Verifikasi dengan ruijie_poe_watchdog."


def t_poe_port_plan(a):
    port = int(a["port"]); enabled = bool(a["enabled"]); force = bool(a.get("force", False))
    if not 1 <= port <= 24:
        return "❌ PoE hanya untuk port 1..24 (port 25/26 tidak mendukung PoE)."
    if not enabled and port == 24 and not force:
        return "❌ Port 24 adalah uplink ke MikroTik. Matikan PoE-nya butuh force=true."
    page = _get_page("poe.cgi")
    if page in ("__TIMEOUT__", "__NOCURL__") or len(page) < 500:
        return "❌ Tidak bisa membaca status PoE sekarang. Plan dibatalkan."
    row = None
    for r in re.findall(r"<tr>(.*?)</tr>", page, re.S):
        if re.search(rf"Port\s+{port}\s*</td>", r):
            row = r
            break
    if row is None:
        return f"❌ Baris port {port} tidak ditemukan di halaman PoE."
    m = re.search(rf'<input[^>]*id="checkBtn_{port - 1}"[^>]*>', row)
    if not m:
        return f"❌ Kontrol PoE untuk port {port} tidak ditemukan."
    cur_on = "checked" in m.group(0)
    pw = re.search(r'<span data-d="(\d+)"', row)
    watt = f"{int(pw.group(1)) / 1000:.1f}" if pw else "?"
    tok = _new_token("poe_port", {"port": port, "enabled": enabled})
    warn = ("  ⚠️ port ini sedang menyuplai " + watt + " W. Mematikan PoE akan mematikan perangkat di port itu.\n"
            if cur_on and not enabled else "")
    return (f"⚠️ PRATINJAU (belum dieksekusi)\n"
            f"  aksi : PoE port {port} {'ON' if enabled else 'OFF'}\n"
            f"  nilai lama: {'ON' if cur_on else 'OFF'} ({watt} W)\n"
            f"  via  : POST poe.cgi (mode, portid={port - 1})\n"
            f"  risiko: SEDANG. Perangkat di port ini mati atau hidup lagi.\n"
            f"{warn}"
            f"  rollback: ruijie_poe_port_plan port={port} enabled={str(cur_on).lower()}, lalu apply.\n\n"
            f"Untuk eksekusi, panggil ruijie_poe_port_apply dengan confirm_token=\"{tok}\"")


def t_poe_port_apply(a):
    tok = a.get("confirm_token")
    if not tok:
        return "❌ butuh confirm_token dari ruijie_poe_port_plan."
    rec = PENDING.get(tok)
    bad = _check_token(tok, "poe_port")
    if bad:
        return bad
    PENDING.pop(tok, None)
    args = rec[1]
    # portid 0-based, sama dengan kontrol checkBtn_N di halaman PoE
    out = _post("poe.cgi", {"mode": 1 if args["enabled"] else 0, "portid": args["port"] - 1})
    if out in ("__TIMEOUT__", "__NOCURL__"):
        return f"🟡 perintah terkirim tapi balasan timeout ({out}). Cek ruijie_poe."
    return f"✅ PoE port {args['port']} dikirim. balasan: {out[:200]!r}. Verifikasi dengan ruijie_poe."


TOOLS = [
    {"name": "ruijie_poe_watchdog_plan", "description": "TULIS (langkah 1/2): pratinjau ubah watchdog PoE. Tidak mengubah apa pun.",
     "inputSchema": {"type": "object", "properties": {"enabled": {"type": "boolean"}, "interval": {"type": "integer"}}, "required": ["enabled"], "additionalProperties": False}},
    {"name": "ruijie_poe_watchdog_apply", "description": "TULIS (langkah 2/2): jalankan plan watchdog. Butuh confirm_token dari plan.",
     "inputSchema": {"type": "object", "properties": {"confirm_token": {"type": "string"}}, "required": ["confirm_token"], "additionalProperties": False}},
    {"name": "ruijie_poe_port_plan", "description": "TULIS (langkah 1/2): pratinjau PoE on/off satu port (1-24). Tidak mengubah apa pun.",
     "inputSchema": {"type": "object", "properties": {"port": {"type": "integer"}, "enabled": {"type": "boolean"}, "force": {"type": "boolean"}}, "required": ["port", "enabled"], "additionalProperties": False}},
    {"name": "ruijie_poe_port_apply", "description": "TULIS (langkah 2/2): jalankan plan PoE port. Butuh confirm_token dari plan.",
     "inputSchema": {"type": "object", "properties": {"confirm_token": {"type": "string"}}, "required": ["confirm_token"], "additionalProperties": False}},
    {"name": "ruijie_poe_watchdog", "description": "Status PoE watchdog dan interval ping (read-only).",
     "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False}},
    {"name": "ruijie_poe_forced", "description": "Status Non-Standard (Forced PoE) per port (read-only).",
     "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False}},
    {"name": "ruijie_health", "description": "Cek jalur ke switch: Web UI + SNMP siap/tidak. Pakai ini dulu kalau tool lain gagal.",
     "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False}},
    {"name": "ruijie_system_info", "description": "Info sistem switch (model, firmware, MAC, SN, IP, uptime, status cloud). SNMP dulu, lalu Web UI.",
     "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False}},
    {"name": "ruijie_ports", "description": "Tabel 26 port: link (speed/duplex aktual), config speed/duplex, rate Rx/Tx kbps, daya PoE (W), status loop & isolasi.",
     "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False}},
    {"name": "ruijie_poe", "description": "Ringkasan PoE: port yang menyuplai daya + watt per port + total watt.",
     "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False}},
    {"name": "ruijie_mac_table", "description": "MAC forwarding table switch: MAC ↔ port (dari mac.cgi JSON).",
     "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False}},
    {"name": "ruijie_dhcp_snooping", "description": "DHCP snooping: IP ↔ MAC ↔ port (dari rest_get_dhcp_server_info.cgi).",
     "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False}},
    {"name": "ruijie_cloud_status", "description": "Status keterikatan switch ke Ruijie Cloud (Connected/Domain IP/server).",
     "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False}},
    {"name": "ruijie_snmp_get", "description": "SNMP GET satu/beberapa OID (v2c). Contoh: 1.3.6.1.2.1.1.1.0 (sysDescr).",
     "inputSchema": {"type": "object", "properties": {
         "oid": {"type": "string"}, "oids": {"type": "array", "items": {"type": "string"}}},
         "additionalProperties": False}},
    {"name": "ruijie_snmp_walk", "description": "SNMP GETNEXT walk satu subtree (v2c). Contoh: 1.3.6.1.2.1.2 (ifTable).",
     "inputSchema": {"type": "object", "properties": {
         "oid": {"type": "string"}, "max_rows": {"type": "integer"}}, "additionalProperties": False}},
    {"name": "ruijie_set_port_state",
     "description": "TULIS: aktifkan/matikan port. WAJIB dua langkah (panggil tanpa confirm_token → dapat token). Guard: menolak port uplink 24 & port terakhir yang UP tanpa force=true.",
     "inputSchema": {"type": "object", "properties": {
         "port": {"type": "integer"}, "enable": {"type": "boolean"},
         "force": {"type": "boolean"}, "confirm_token": {"type": "string"}},
         "required": ["port"], "additionalProperties": False}},
    {"name": "ruijie_poe_restart",
     "description": "TULIS: restart (power-cycle) PoE satu port. WAJIB dua langkah (panggil tanpa confirm_token → dapat token).",
     "inputSchema": {"type": "object", "properties": {
         "port": {"type": "integer"}, "confirm_token": {"type": "string"}},
         "required": ["port"], "additionalProperties": False}},
]

DISPATCH = {
    "ruijie_health": t_health,
    "ruijie_system_info": t_system_info,
    "ruijie_ports": t_ports,
    "ruijie_poe": t_poe,
    "ruijie_poe_watchdog_plan": t_poe_watchdog_plan,
    "ruijie_poe_watchdog_apply": t_poe_watchdog_apply,
    "ruijie_poe_port_plan": t_poe_port_plan,
    "ruijie_poe_port_apply": t_poe_port_apply,
    "ruijie_poe_watchdog": t_poe_watchdog,
    "ruijie_poe_forced": t_poe_forced,
    "ruijie_mac_table": t_mac_table,
    "ruijie_dhcp_snooping": t_dhcp_snooping,
    "ruijie_cloud_status": t_cloud_status,
    "ruijie_snmp_get": t_snmp_get,
    "ruijie_snmp_walk": t_snmp_walk,
    "ruijie_set_port_state": t_port_set_state,
    "ruijie_poe_restart": t_poe_restart,
}


def call_tool(name, args):
    fn = DISPATCH.get(name)
    if not fn:
        return f"❌ tool tidak dikenal: {name}"
    try:
        return fn(args or {})
    except KeyError as e:
        return f"❌ argumen wajib kurang: {e}"
    except Exception as e:
        return f"❌ error internal: {type(e).__name__}: {e}"


# ─────────────────────────────────────────────────────────────────────────────
# JSON-RPC stdio loop
# ─────────────────────────────────────────────────────────────────────────────
def respond(mid, result):
    return {"jsonrpc": "2.0", "id": mid, "result": result}


def error_result(mid, code, message):
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": code, "message": message}}


def handle(msg):
    m = msg.get("method")
    mid = msg.get("id")
    params = msg.get("params") or {}
    if m == "initialize":
        return respond(mid, {
            "protocolVersion": params.get("protocolVersion", PROTOCOL_VERSION),
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
        })
    if m in ("notifications/initialized", "initialized"):
        return None
    if m == "ping":
        return respond(mid, {})
    if m == "tools/list":
        return respond(mid, {"tools": TOOLS})
    if m == "tools/call":
        text = call_tool(params.get("name"), params.get("arguments") or {})
        return respond(mid, {"content": [{"type": "text", "text": text}], "isError": False})
    if m == "resources/list":
        return respond(mid, {"resources": []})
    if m == "prompts/list":
        return respond(mid, {"prompts": []})
    if mid is not None:
        return error_result(mid, -32601, f"Method not found: {m}")
    return None


def main():
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            continue
        out = handle(msg)
        if out is not None:
            sys.stdout.write(json.dumps(out) + "\n")
            sys.stdout.flush()


if __name__ == "__main__":
    main()
