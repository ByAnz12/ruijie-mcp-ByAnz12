# ruijie-mcp-ByAnz12

![Ruijie RG-ES226GC-P](docs/ruijie-rg-es226gc-p.png)

*Switch: Ruijie RG-ES226GC-P (24 port RJ45 Gigabit + 2 SFP, PoE).*

Server MCP (Model Context Protocol) **lokal** supaya Hermes bisa membaca — dan
dengan konfirmasi, mengubah — switch manage Ruijie di toko `192.168.1.1`.

Tanpa dependensi Python eksternal: stdlib + `curl` (biner sistem).

## Isi

| Berkas | Fungsi |
|---|---|
| `ruijie_mcp.py` | server MCP (stdio, JSON-RPC 2.0) |
| `~/.local/bin/ruijie-mcp-launch.sh` | launcher: memuat kredensial lalu menjalankan server |
| `~/.ruijie-mcp/env` | kredensial (mode **600**) |

## Kredensial

`~/.ruijie-mcp/env`:

```
RUIJIE_HOST=http://192.168.1.1
RUIJIE_USER=admin
RUIJIE_PASS=<password switch>
RUIJIE_SNMP_HOST=192.168.1.1
RUIJIE_SNMP_PORT=161
RUIJIE_SNMP_COMMUNITY=<community SNMP>
```

Kredensial **tidak** ditulis ke `~/.hermes/config.yaml` — launcher yang memuatnya.
Launcher memakai `read` + parameter-expansion, **bukan** `.`/`source`, supaya
password yang memuat `$`, `` ` ``, atau `"` tidak rusak saat dimuat.

## Registrasi

```bash
hermes mcp add ruijie --command ~/.local/bin/ruijie-mcp-launch.sh
# lalu /reload-mcp (atau sesi baru) supaya tool masuk ke sesi yang sedang jalan
```

## Dua jalur data

1. **SNMP v2c** — utama, cepat, stabil. **Butuh SNMP dinyalakan di UI switch.**
   Implementasi SNMP sendiri (stdlib `socket`), tanpa `net-snmp`/`pysnmp`.
2. **Web UI lokal** — fallback, selalu tersedia, tapi lambat / satu sesi / sering
   menggantung. Server melakukan login ulang + 3× retry tiap permintaan.

Cek kesiapan keduanya: tool **`ruijie_health`**.

### SNMP: TIDAK ADA di switch ini

Diverifikasi 11 Okt 2026 — **RG-ES226GC-P (ESW_1.0(1)B1P48, HW 2.20) tidak punya SNMP**:

- menu UI lengkap (`index.cgi`, 48 KB, 35 tautan) → **nol** kemunculan `snmp`
- `snmp.cgi`, `snmp.cgi?page=setting`, `rest_get_snmp_info.cgi`, `rest_snmp.cgi`,
  `system.cgi?page=snmp` → semua balas **2 byte**
- udp/161, 162, 1161 → **diam** (timeout)

Jadi **tidak ada yang bisa dinyalakan** — bukan soal community atau ACL. Tool SNMP
(`ruijie_snmp_get` / `ruijie_snmp_walk`) tetap ada di server ini untuk dipakai pada
switch lain yang mendukung; `ruijie_health` melaporkannya sebagai **info**, bukan warning.

Semua data (port, PoE, MAC table, DHCP snooping, info sistem, status cloud) didapat
lewat Web UI — sudah tercakup oleh tool yang ada.

## Tool

### Baca

| Tool | Isi |
|---|---|
| `ruijie_health` | kesiapan Web UI + SNMP (pakai ini dulu kalau tool lain gagal) |
| `ruijie_system_info` | model, firmware, MAC, SN, IP, uptime, status cloud |
| `ruijie_ports` | 26 port: link aktual, config speed/duplex, rate Rx/Tx kbps, PoE W, loop, isolasi |
| `ruijie_poe` | port penyuplai PoE + watt per port + total watt |
| `ruijie_mac_table` | MAC ↔ port (`mac.cgi?page=fwd_tbl_json`) |
| `ruijie_dhcp_snooping` | IP ↔ MAC ↔ port (`rest_get_dhcp_server_info.cgi`) |
| `ruijie_cloud_status` | keterikatan ke Ruijie Cloud |
| `ruijie_snmp_get` | SNMP GET satu/beberapa OID |
| `ruijie_snmp_walk` | SNMP GETNEXT walk satu subtree |

### Tulis — wajib konfirmasi dua langkah

| Tool | Efek |
|---|---|
| `ruijie_set_port_state` | aktifkan/matikan port (`port`, `enable`) |
| `ruijie_poe_restart` | power-cycle PoE satu port (`port`) |

Alur: panggil **tanpa** `confirm_token` → dapat pratinjau + token (berlaku 5 menit)
→ panggil ulang dengan token. Token sekali pakai.

**Guard:** menolak mematikan port **24 (uplink ke MikroTik)** dan menolak
mematikan port terakhir yang masih UP — kecuali `force=true`.

Endpoint tulis: `POST port.cgi` (`cmd=static`, param `state/flow/duplex/speed/portid`)
dan `POST home.cgi` (`cmd=poe_restart`).

## Batasan yang sudah diketahui

- `rest_get_*.cgi` sebagian besar **kosong** (2 byte); hanya `rest_get_dhcp_server_info.cgi`
  yang mengembalikan JSON. Yang andal: `mac.cgi?page=fwd_tbl_json`, `home.cgi`, `cloud.cgi`.
- `home.cgi` = satu-satunya sumber tabel port lengkap; kalau UI berubah, parser
  `parse_ports()` perlu disesuaikan.
- Uptime switch tampil `--:--:--` di Web UI (kosmetik firmware).
- SNMP belum aktif per 11 Okt 2026 → tool SNMP akan melapor timeout sampai
  dinyalakan di UI.

## Uji cepat tanpa Hermes

```bash
printf '%s\n' \
 '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}' \
 '{"jsonrpc":"2.0","id":2,"method":"tools/call","params":{"name":"ruijie_ports","arguments":{}}}' \
 | ~/.local/bin/ruijie-mcp-launch.sh
```


## Catatan penting: nomor port
Form web switch memakai nomor port berbasis 0. Port 1 = `portid 0`, port 7 = `portid 6`.
Server ini sudah mengirim `port - 1` untuk `ruijie_poe_restart` dan `ruijie_set_port_state`.
Kalau kamu memodifikasi kode, jangan hilangkan pengurangan tersebut: tanpanya perintah untuk
port N akan mengenai port N+1 (termasuk uplink).
Sebelum tool tulis dipakai, cek dulu lewat read-only bahwa option "Port 7" bernilai `6`.

## Lisensi
MIT, lihat file `LICENSE`.

## Tool baru: PoE dan watchdog (tulis dengan plan/apply)
| Tool | Fungsi |
|---|---|
| `ruijie_poe_watchdog` | baca status watchdog PoE dan interval (read-only) |
| `ruijie_poe_forced` | baca status Non-Standard (Forced PoE) per port (read-only) |
| `ruijie_poe_watchdog_plan` | pratinjau ubah watchdog (`enabled`, `interval` 90-1800). Tidak mengubah apa pun |
| `ruijie_poe_watchdog_apply` | jalankan plan watchdog. Butuh `confirm_token` dari plan |
| `ruijie_poe_port_plan` | pratinjau PoE on/off satu port (`port` 1-24, `enabled`). Port 24 butuh `force=true` untuk dimatikan |
| `ruijie_poe_port_apply` | jalankan plan PoE port. Butuh `confirm_token` dari plan |

Alur tulis: panggil plan dulu, periksa nilai lama dan rollback yang ditampilkan, lalu apply dengan token (sekali pakai, berlaku 5 menit).
Verifikasi setelah apply: balasan POST dari switch berupa HTML halaman, bukan konfirmasi, jadi cek status di halaman PoE (`poe.cgi`) atau `ruijie_poe`.
Tes yang sudah dilakukan: port 11 (kosong) dimatikan lalu dinyalakan lagi, dan keduanya terverifikasi di halaman PoE.
