"""TurboLink - multi-link BitTorrent downloader (libtorrent 2.x, Windows).

Every physical internet link (Wi-Fi, USB-tethered phones, Ethernet) gets its
own listen socket, tracker announces and DHT node, and outgoing peer
connections are spread across the links by binding each socket to an
adapter. No bonding tunnel in the path.

  turbolink                          asks: 1) download folder  2) magnet link(s) - then starts.
                                     Files already in that folder (from TurboLink, qBittorrent or any
                                     other client, incl. .!qB/.!ut/.part partials) are verified piece by
                                     piece and the download resumes from there.
  turbolink --save D:\\Downloads "magnet:?xt=..."    skip the questions
  turbolink --from-qbittorrent       take over qBittorrent's unfinished torrents (exit qBittorrent first)
  turbolink --no-pin                 don't bind to links (let Windows/NetMerge route) - for comparison
  turbolink --seed                   keep seeding after a download completes (default: stop, saves mobile data)

Keys:  a add links   p pause/resume   x remove (keeps files)   up/down select   q quit
"""
import argparse
import json
import msvcrt
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections import defaultdict, deque

import libtorrent as lt

VERSION = "1.0"
HOME = os.path.join(os.environ["LOCALAPPDATA"], "TurboLink")
RESUME_DIR = os.path.join(HOME, "resume")
CONFIG = os.path.join(HOME, "config.json")
TRACKER_LIST_URL = "https://raw.githubusercontent.com/ngosang/trackerslist/master/trackers_best.txt"
SKIP_ADAPTERS = ("net-merge", "vEthernet", "Loopback", "Bluetooth", "VirtualBox", "VMware")
MB = 1024 * 1024
STATE = {0: "queued", 1: "verifying", 2: "metadata", 3: "downloading", 4: "finished",
         5: "seeding", 6: "allocating", 7: "resuming"}
NOWIN = 0x08000000  # CREATE_NO_WINDOW


# ================================================================ links ====
def detect_links():
    ps = r"""
    Get-NetIPConfiguration | Where-Object { $_.IPv4DefaultGateway -and $_.NetAdapter.Status -eq 'Up' } | ForEach-Object {
      $v6 = @(Get-NetIPAddress -InterfaceIndex $_.InterfaceIndex -AddressFamily IPv6 -ErrorAction SilentlyContinue |
              Where-Object { $_.PrefixOrigin -eq 'RouterAdvertisement' -and $_.AddressState -eq 'Preferred' })
      [pscustomobject]@{
        alias = $_.InterfaceAlias; desc = $_.InterfaceDescription; guid = $_.NetAdapter.InterfaceGuid
        v4 = @($_.IPv4Address.IPAddress)[0]
        v6 = @($v6 | Sort-Object { $_.SuffixOrigin -ne 'Link' } | Select-Object -First 1 -ExpandProperty IPAddress)
        v6all = @($v6 | ForEach-Object IPAddress)
      }
    } | ConvertTo-Json -Depth 3
    """
    try:
        out = subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True,
                             text=True, timeout=20, creationflags=NOWIN).stdout
        data = json.loads(out or "[]")
    except Exception:
        return []
    if isinstance(data, dict):
        data = [data]
    links = []
    for l in data:
        if any(s.lower() in (l["alias"] + l["desc"]).lower() for s in SKIP_ADAPTERS):
            continue
        l["v6"] = (l["v6"] or [None])[0] if isinstance(l["v6"], list) else l["v6"]
        l["v6all"] = l.get("v6all") or []
        d = l["desc"].lower()
        l["name"] = ("iPhone" if "apple" in d else "Android" if ("samsung" in d or "ndis" in d)
                     else "Wi-Fi" if ("wi-fi" in d or "wireless" in d or "802.11" in d) else l["alias"])
        links.append(l)
    return links


def link_key(links):
    return tuple(sorted((l["guid"], l["v4"], l.get("v6") or "") for l in links))


# ============================================================= settings ====
def base_settings():
    return {
        "connections_limit": 1500,
        "allow_multiple_connections_per_ip": True,   # many peers share carrier-NAT IPs
        "connection_speed": 150,                      # phone NAT tables choke on more
        "smooth_connects": False,
        "torrent_connect_boost": 255,
        "num_want": 1000,
        "max_peerlist_size": 10000,
        "max_paused_peerlist_size": 10000,
        "peer_connect_timeout": 7,
        "min_reconnect_time": 20,
        "max_failcount": 2,
        "inactivity_timeout": 120,
        "peer_turnover": 10,
        "peer_turnover_cutoff": 90,
        "peer_turnover_interval": 120,
        "choking_algorithm": int(lt.choking_algorithm_t.rate_based_choker),
        "request_queue_time": 3,
        "max_out_request_queue": 1500,
        "request_timeout": 15,
        "piece_timeout": 10,
        "whole_pieces_threshold": 20,
        "send_buffer_watermark": 3 * MB,
        "listen_queue_size": 3000,
        "enable_dht": True,
        "enable_lsd": True,
        "enable_upnp": True,
        "enable_natpmp": True,
        "announce_to_all_trackers": True,
        "announce_to_all_tiers": True,
        "max_concurrent_http_announces": 300,
        "active_downloads": -1,
        "active_seeds": -1,
        "active_limit": -1,
        "download_rate_limit": 0,
        "upload_rate_limit": 0,
        "mixed_mode_algorithm": int(lt.bandwidth_mixed_algo_t.prefer_tcp),
        "aio_threads": 16,
        "hashing_threads": 8,
        "file_pool_size": 5000,
        "checking_mem_usage": 4096,
        "max_queued_disk_bytes": 64 * MB,             # default 1 MiB stalls around 50 MB/s
        "alert_mask": int(lt.alert_category.error | lt.alert_category.status | lt.alert_category.storage),
        "user_agent": f"TurboLink/{VERSION} libtorrent/{lt.__version__}",
    }


def link_settings(links, port, pin):
    if not pin or not links:
        return {"listen_interfaces": f"0.0.0.0:{port},[::]:{port}", "outgoing_interfaces": ""}
    listen, outgoing = [], []
    for l in links:
        listen.append(f"{l['v4']}:{port}")
        if l.get("v6"):
            listen.append(f"[{l['v6']}]:{port}")
        outgoing.append(l["guid"])  # by adapter: libtorrent picks the matching v4/v6 address per peer
    return {"listen_interfaces": ",".join(listen), "outgoing_interfaces": ",".join(outgoing)}


# ============================================================ fetching ====
def fetch(url, links, dest):
    """Download a small file, trying each physical link directly (bypasses tunnels that reset)."""
    for ip in [l["v4"] for l in links] + [None]:
        cmd = ["curl.exe", "-sfL", "--connect-timeout", "5", "--max-time", "15", "-o", dest]
        if ip:
            cmd += ["--interface", ip]
        if subprocess.run(cmd + [url], creationflags=NOWIN).returncode == 0:
            return True
    return False


def fetch_trackers(links):
    tmp = os.path.join(tempfile.gettempdir(), "turbolink-trackers.txt")
    if fetch(TRACKER_LIST_URL, links, tmp):
        with open(tmp, encoding="utf-8", errors="ignore") as f:
            return [t.strip() for t in f if t.strip()]
    return []


def parse_inputs(text):
    """magnet links, http(s) .torrent URLs, local .torrent paths, bare 40/64-hex info-hashes."""
    pat = (r'magnet:\?[^\s"\']+|https?://[^\s"\']+|"[^"]+\.torrent"|\'[^\']+\.torrent\''
           r'|\S+\.torrent|\b[0-9a-fA-F]{64}\b|\b[0-9a-fA-F]{40}\b')
    return [i.strip("\"'") for i in re.findall(pat, text)]


def read_paste(header):
    print(header)
    buf = []
    while True:
        try:
            line = input()
        except EOFError:
            break
        if not line.strip():
            break
        buf.append(line)
    return parse_inputs("\n".join(buf))


def load_cfg():
    try:
        with open(CONFIG) as f:
            return json.load(f)
    except Exception:
        return {}


def save_cfg(cfg):
    os.makedirs(HOME, exist_ok=True)
    with open(CONFIG, "w") as f:
        json.dump(cfg, f, indent=2)


def ask_location(default=None):
    """Ask where to download. Enter keeps the last folder. Creates the folder if needed."""
    while True:
        hint = f"  [Enter = {default}]" if default else ""
        try:
            p = input(f"\nDownload location (folder){hint}:\n> ").strip().strip("\"'")
        except EOFError:
            p = ""
            if not default:
                sys.exit("No download location given.")
        p = p or default or ""
        if not p:
            continue
        p = os.path.abspath(os.path.expandvars(os.path.expanduser(p)))
        if os.path.isfile(p):
            print("  That is a file, not a folder. Try again.")
            continue
        if not os.path.isdir(p):
            try:
                os.makedirs(p)
                print(f"  created {p}")
            except OSError as e:
                print(f"  can't create it: {e}")
                continue
        else:
            print(f"  using {p}")
        return p


def ask_links(allow_empty=False):
    """Ask for magnet links / .torrent files / URLs until at least one is understood."""
    while True:
        items = read_paste("\nPaste magnet link(s), .torrent file paths or .torrent URLs "
                           "(any number of lines), then press Enter on an empty line:")
        if items:
            kinds = defaultdict(int)
            for i in items:
                kinds["magnet" if i.startswith("magnet:") else "URL" if i.startswith("http")
                      else "info-hash" if re.fullmatch(r"[0-9a-fA-F]{40,64}", i) else "file"] += 1
            print("  got " + ", ".join(f"{n} {k}{'s' if n > 1 else ''}" for k, n in kinds.items()))
            return items
        if allow_empty:
            return []
        print("  No magnet link or .torrent recognised - try again.")


def qbt_running():
    out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq qbittorrent.exe", "/NH"],
                         capture_output=True, text=True, creationflags=NOWIN).stdout.lower()
    return "qbittorrent.exe" in out


def qbt_has(ih_hex):
    return bool(ih_hex) and os.path.exists(
        os.path.join(os.environ["LOCALAPPDATA"], "qBittorrent", "BT_backup", ih_hex + ".fastresume"))


PARTIAL_EXTS = (".!qB", ".!ut", ".part", ".bc!")  # qBittorrent, uTorrent, generic, BitComet


def prepare_existing(ti, save):
    """Find this torrent's files already in `save` (incl. other clients' partial-file names,
    which are renamed back). Returns (files, bytes) or None if nothing is there."""
    fs = ti.files()
    n = total = 0
    for i in range(fs.num_files()):
        rel = fs.file_path(i)
        if ".pad" in rel.replace("\\", "/").split("/"):
            continue
        p = os.path.join(save, rel)
        if not os.path.exists(p):
            for ext in PARTIAL_EXTS:
                if os.path.exists(p + ext):
                    try:
                        os.rename(p + ext, p)
                    except OSError:
                        pass
                    break
        if os.path.isfile(p):
            n += 1
            total += os.path.getsize(p)
    return (n, total) if n else None


def hashes(atp):
    """(hex used for our resume file, v1 hex used by qBittorrent)"""
    ih = atp.ti.info_hashes() if atp.ti is not None else atp.info_hashes
    best = str(ih.get_best())
    v1 = str(ih.v1) if ih.has_v1() else None
    return best, v1


# ================================================================= app ====
class App:
    def __init__(self, args, save_path):
        self.a = args
        os.makedirs(RESUME_DIR, exist_ok=True)
        self.cfg = load_cfg()
        self.save_path = save_path
        self.cfg["save"] = save_path
        save_cfg(self.cfg)
        self.pending_meta = {}    # magnet handles waiting for metadata -> save path
        self.verifying = set()    # handles re-checking existing data
        self.pin = not args.no_pin
        self.links = detect_links()
        self.lkey = link_key(self.links)
        s = base_settings()
        s.update(link_settings(self.links, args.port, self.pin))
        # A full uplink on a phone link delays the ACKs and piece requests the download needs:
        # ping balloons to seconds and download collapses. Cap upload below the phones' uplink.
        self.up_cap = max(0.0, args.up_limit if args.up_limit is not None else float(self.cfg.get("up_limit", 1.5)))
        s["upload_rate_limit"] = int(self.up_cap * MB)
        # count payload only: at 50+ MB/s down the ACK overhead alone would eat a small cap
        s["rate_limit_ip_overhead"] = False
        self.ses = lt.session(s)
        self.trackers = [] if args.no_extra_trackers else fetch_trackers(self.links)
        self.handles = []
        self.sel = 0
        self.msgs = deque(maxlen=4)
        self.t0 = time.time()
        self.hist = deque(maxlen=400)
        self.link_hist = defaultdict(lambda: deque(maxlen=200))
        self.link_peak = defaultdict(float)
        self.peak = 0.0
        self.dht_nodes = 0
        self.metric_idx = {m.name: m.value_index for m in lt.session_stats_metrics()}
        self.last_link_check = time.time()
        self.last_resume_save = time.time()

    def log(self, m):
        self.msgs.append(time.strftime("%H:%M:%S  ") + m)

    # ---- adding ----
    def _add(self, atp, quiet=False, save=None, from_qbt=False):
        """Add a torrent into `save`. Order of preference for picking up earlier progress:
        1) TurboLink's own saved progress for this torrent in this same folder (instant),
        2) files already in the folder (any client's) -> verified piece by piece, then resumed,
        3) nothing there -> fresh download."""
        save = os.path.abspath(save or self.save_path)
        best, v1 = hashes(atp)
        if not from_qbt and qbt_running() and qbt_has(v1):
            self.log("! qBittorrent has this torrent - exit qBittorrent (File > Exit) first, then add it again")
            return None
        resumed = False
        rp = os.path.join(RESUME_DIR, best + ".fastresume")
        if not from_qbt and os.path.exists(rp):
            try:
                with open(rp, "rb") as fh:
                    r = lt.read_resume_data(fh.read())
                if os.path.normcase(os.path.abspath(r.save_path)) == os.path.normcase(save):
                    if r.ti is None and atp.ti is not None:
                        r.ti = atp.ti
                    atp, resumed = r, True
            except Exception:
                pass
        if not from_qbt:
            atp.save_path = save
        atp.flags &= ~lt.torrent_flags.paused & ~lt.torrent_flags.auto_managed & ~lt.torrent_flags.upload_mode
        if resumed and atp.ti is None:
            resumed = False  # quit before metadata arrived last time: treat as a fresh magnet
        if atp.ti is not None and atp.ti.priv() and not self.a.allow_private:
            self.log(f"SKIPPED private torrent {atp.ti.name()[:40]} (use --allow-private)")
            return None
        existing = None
        magnet_wait = False
        if not resumed and not from_qbt:
            if atp.ti is not None:
                existing = prepare_existing(atp.ti, save)
            else:
                # magnet: fetch metadata without writing anything, so existing files can be
                # found (and partial-file names fixed) before any data lands on disk
                atp.flags |= lt.torrent_flags.upload_mode
                magnet_wait = True
        try:
            h = self.ses.add_torrent(atp)
        except RuntimeError as e:
            if "already" in str(e).lower() or "duplicate" in str(e).lower():
                self.log("already in the list - skipped")
                return None
            raise
        if h in self.handles:
            if not quiet:
                self.log("already in the list: " + (h.status().name or "torrent")[:50])
            return h
        self.handles.append(h)
        ti = h.torrent_file()
        if not (ti is not None and ti.priv()):  # never add public trackers to a private torrent
            for i, t in enumerate(self.trackers):
                h.add_tracker({"url": t, "tier": 100 + i})
        name = ti.name()[:55] if ti else "magnet"
        if magnet_wait:
            self.pending_meta[best] = save
            self.log(f"added  {name} - fetching metadata, then checking {save} for existing data")
        elif resumed:
            self.log(f"added  {name} - continuing from saved progress")
        elif existing:
            self._verify(h, existing)
        elif not quiet:
            self.log(f"added  {name} - nothing in the folder yet, starting fresh")
        return h

    def _verify(self, h, existing):
        n, size = existing
        self.verifying.add(str(h.info_hashes().get_best()))
        h.force_recheck()
        self.log(f"found existing data: {n} file(s) ({self.sz(size)}) - verifying every piece, then resuming")

    def add_inputs(self, items):
        for it in items:
            try:
                if it.startswith("magnet:"):
                    self._add(lt.parse_magnet_uri(it))
                elif re.fullmatch(r"[0-9a-fA-F]{40}", it):
                    self._add(lt.parse_magnet_uri("magnet:?xt=urn:btih:" + it))
                elif re.fullmatch(r"[0-9a-fA-F]{64}", it):
                    self._add(lt.parse_magnet_uri("magnet:?xt=urn:btmh:1220" + it))
                elif it.startswith(("http://", "https://")):
                    tmp = os.path.join(tempfile.gettempdir(), f"turbolink-{int(time.time() * 1000)}.torrent")
                    if not fetch(it, self.links, tmp):
                        self.log("download failed: " + it[:70])
                        continue
                    atp = lt.add_torrent_params()
                    atp.ti = lt.torrent_info(tmp)
                    self._add(atp)
                    os.remove(tmp)
                elif os.path.isfile(it):
                    atp = lt.add_torrent_params()
                    atp.ti = lt.torrent_info(it)
                    self._add(atp)
                else:
                    self.log("not understood: " + it[:70])
            except Exception as e:
                self.log(f"error adding {it[:40]}: {e}")

    def import_qbittorrent(self):
        if qbt_running():
            sys.exit("qBittorrent is running. Exit it (File > Exit) first - two clients must never write the same files.")
        d = os.path.join(os.environ["LOCALAPPDATA"], "qBittorrent", "BT_backup")
        n = 0
        for f in sorted(os.listdir(d)):
            if not f.endswith(".fastresume"):
                continue
            with open(os.path.join(d, f), "rb") as fh:  # read only: qBittorrent's files are never modified
                atp = lt.read_resume_data(fh.read())
            tp = os.path.join(d, f[:-len(".fastresume")] + ".torrent")
            if atp.ti is None and os.path.exists(tp):
                atp.ti = lt.torrent_info(tp)
            if atp.ti is not None and sum(1 for b in atp.have_pieces if b) >= atp.ti.num_pieces():
                continue
            if self._add(atp, from_qbt=True):
                n += 1
        self.log(f"imported {n} unfinished torrent(s) from qBittorrent (Force recheck them in qBittorrent later)")

    # ---- runtime ----
    def recheck_links(self):
        self.last_link_check = time.time()
        links = detect_links()
        k = link_key(links)
        if links and k != self.lkey:
            old, cur = {l["name"] for l in self.links}, {l["name"] for l in links}
            self.links, self.lkey = links, k
            self.ses.apply_settings(link_settings(links, self.a.port, self.pin))
            self.log(f"links changed  +{','.join(cur - old) or '-'}  -{','.join(old - cur) or '-'}  (rebound)")

    def handle_alerts(self):
        for al in self.ses.pop_alerts():
            try:
                self._alert(al)
            except Exception as e:  # one odd alert must never take the app down
                self.log(f"! alert {type(al).__name__}: {e}")

    def _alert(self, al):
            if isinstance(al, lt.session_stats_alert):
                v = al.values
                self.dht_nodes = v.get("dht.dht_nodes", 0) if isinstance(v, dict) else v[self.metric_idx["dht.dht_nodes"]]
            elif isinstance(al, lt.torrent_finished_alert):
                self.log("DONE   " + al.torrent_name[:60])
                if not self.a.seed:
                    al.handle.pause()
                al.handle.save_resume_data(lt.torrent_handle.save_info_dict)
            elif isinstance(al, lt.metadata_received_alert):
                h = al.handle
                key = str(h.info_hashes().get_best())
                save = self.pending_meta.pop(key, None)
                self.log("metadata ok  " + al.torrent_name[:55])
                if save is not None:
                    existing = prepare_existing(h.torrent_file(), save)
                    h.unset_flags(lt.torrent_flags.upload_mode)
                    if existing:
                        self._verify(h, existing)
                    else:
                        self.log("nothing in the folder yet - starting fresh")
                h.save_resume_data(lt.torrent_handle.save_info_dict)
            elif isinstance(al, lt.torrent_checked_alert):
                key = str(al.handle.info_hashes().get_best())
                st = al.handle.status()
                if key in self.verifying and st.state != lt.torrent_status.checking_files:
                    self.verifying.discard(key)
                    self.log(f"verified: {st.progress * 100:.1f}% already downloaded "
                             f"({self.sz(st.total_wanted_done)}) - resuming the rest")
                    al.handle.save_resume_data(lt.torrent_handle.save_info_dict)
            elif isinstance(al, lt.save_resume_data_alert):
                self._write_resume(al)
            elif isinstance(al, (lt.listen_failed_alert, lt.file_error_alert, lt.torrent_error_alert,
                                 lt.metadata_failed_alert)):
                self.log("! " + al.message()[:100])

    def _write_resume(self, al):
        if al.handle not in self.handles:
            return  # removed meanwhile
        name = str(al.handle.info_hashes().get_best())
        with open(os.path.join(RESUME_DIR, name + ".fastresume"), "wb") as f:
            f.write(lt.write_resume_data_buf(al.params))

    def save_all(self, timeout=15):
        pending = 0
        for h in self.handles:
            if h.is_valid():
                h.save_resume_data(lt.torrent_handle.save_info_dict)
                pending += 1
        end = time.time() + timeout
        while pending and time.time() < end:
            self.ses.wait_for_alert(500)
            for al in self.ses.pop_alerts():
                if isinstance(al, lt.save_resume_data_alert):
                    self._write_resume(al)
                    pending -= 1
                elif isinstance(al, lt.save_resume_data_failed_alert):
                    pending -= 1

    def remove_selected(self):
        if not self.handles:
            return
        h = self.handles.pop(self.sel)
        name = str(h.info_hashes().get_best())
        self.ses.remove_torrent(h)
        try:
            os.remove(os.path.join(RESUME_DIR, name + ".fastresume"))
        except OSError:
            pass
        self.sel = max(0, min(self.sel, len(self.handles) - 1))
        self.log("removed from list (files kept)")

    def toggle_pause(self):
        if not self.handles:
            return
        h = self.handles[self.sel]
        if h.status().flags & lt.torrent_flags.paused:
            h.resume()
            self.log("resumed")
        else:
            h.pause()
            self.log("paused")

    UP_CAPS = (0.5, 1.0, 1.5, 2.0, 3.0, 5.0, 0.0)  # MB/s, 0 = unlimited

    def cap_txt(self):
        return f"{self.up_cap:g} MB/s" if self.up_cap else "none"

    def cycle_up_cap(self):
        caps = self.UP_CAPS
        i = min(range(len(caps)), key=lambda k: abs(caps[k] - self.up_cap))
        self.up_cap = caps[(i + 1) % len(caps)]
        self.ses.apply_settings({"upload_rate_limit": int(self.up_cap * MB)})
        self.cfg["up_limit"] = self.up_cap
        save_cfg(self.cfg)
        self.log(f"upload cap -> {self.cap_txt()}  (watch the RTT column: lower ping = faster download)")

    def prompt_add(self):
        sys.stdout.write("\x1b[2J\x1b[H\x1b[?25h")
        sys.stdout.flush()
        print("ADD TORRENTS  (downloads keep running meanwhile; empty link list = cancel)")
        save = ask_location(self.save_path)
        items = ask_links(allow_empty=True)
        sys.stdout.write("\x1b[?25l\x1b[2J")
        if items:
            self.save_path = save
            self.cfg["save"] = save
            save_cfg(self.cfg)
            self.add_inputs(items)

    # ================================================== rendering ====
    def glyphs(self):
        return ("#", ".", " .:-=+*#%@") if self.a.ascii else ("█", "░", " ▁▂▃▄▅▆▇█")

    def bar(self, frac, width):
        full, empty, _ = self.glyphs()
        n = int(round(max(0.0, min(1.0, frac)) * width))
        return full * n + empty * (width - n)

    def spark(self, data, width, top=None):
        ramp = self.glyphs()[2]
        data = list(data)[-width:]
        top = top or max(data + [1])
        s = "".join(ramp[max(0, min(len(ramp) - 1, int(v / top * (len(ramp) - 1) + 0.5)))] for v in data)
        return s.rjust(width)

    @staticmethod
    def sz(b):
        for u in ("B", "KB", "MB", "GB", "TB"):
            if b < 1024 or u == "TB":
                return f"{int(b)} B" if u == "B" else f"{b:.1f} {u}"
            b /= 1024

    @staticmethod
    def eta(sec):
        if sec <= 0 or sec > 99 * 86400:
            return "--"
        h, r = divmod(int(sec), 3600)
        m, s = divmod(r, 60)
        return f"{h}h{m:02d}m" if h else f"{m}m{s:02d}s"

    def collect(self):
        stats = [h.status() for h in self.handles]
        by_link = defaultdict(lambda: {"dn": 0, "up": 0, "n": 0, "rtt": []})
        addr = {}
        for l in self.links:
            addr[l["v4"]] = l["name"]
            for v in l["v6all"]:
                addr[v] = l["name"]
        connecting = 0
        for h, st in zip(self.handles, stats):
            if st.flags & lt.torrent_flags.paused:
                continue
            for p in h.get_peer_info():
                le = p.local_endpoint() if callable(p.local_endpoint) else p.local_endpoint
                ip = le[0]
                if ip in ("0.0.0.0", "::", ""):
                    connecting += 1
                    continue
                d = by_link[addr.get(ip, "tunnel/other")]
                d["dn"] += p.down_speed
                d["up"] += p.up_speed
                d["n"] += 1
                if p.down_speed > 0 and p.rtt:
                    d["rtt"].append(p.rtt)
        return stats, by_link, connecting

    def render(self):
        W = max(100, shutil.get_terminal_size((140, 40)).columns - 1)
        stats, by_link, connecting = self.collect()
        dn = sum(s.download_rate for s in stats)
        up = sum(s.upload_rate for s in stats)
        self.hist.append(dn)
        self.peak = max(self.peak, dn)
        for l in self.links:
            by_link[l["name"]]  # make sure every link has a row
        for k, d in by_link.items():
            self.link_hist[k].append(d["dn"])
            self.link_peak[k] = max(self.link_peak[k], d["dn"])
        tot_dl = sum(s.total_payload_download for s in stats)
        tot_ul = sum(s.total_payload_upload for s in stats)
        peers = sum(s.num_peers for s in stats)
        ut = int(time.time() - self.t0)
        last60 = list(self.hist)[-60:]
        avg60 = sum(last60) / max(1, len(last60))
        hl, sl = "=" * W, "-" * W
        mode = "PINNED per link" if self.pin else "UNPINNED (OS / NetMerge routing)"
        L = [hl,
             f" TURBOLINK {VERSION}  |  libtorrent {lt.__version__}  |  {mode}  |  {len(self.links)} links  |  "
             f"DHT {self.dht_nodes} nodes  |  uptime {ut // 3600}:{ut % 3600 // 60:02d}:{ut % 60:02d}",
             hl,
             f"  DOWN {dn / MB:7.2f} MB/s  ({dn * 8 / 1e6:5.0f} Mbps)   avg60 {avg60 / MB:6.2f}   "
             f"peak {self.peak / MB:6.2f}   |   UP {up / MB:5.2f} MB/s (cap {self.cap_txt()})   |   "
             f"peers {peers} + {connecting} connecting",
             "  " + self.spark(self.hist, W - 4, max(self.peak, 1)),
             f"  session {self.sz(tot_dl)} down / {self.sz(tot_ul)} up   |   +{len(self.trackers)} extra trackers   |   "
             f"-> {self.save_path if len(self.save_path) < 50 else '...' + self.save_path[-47:]}",
             sl]
        # ---- links ----
        sw = max(10, W - 100)
        L.append(f"  {'LINK':<10}{'ADDRESS':<17}{'DOWN MB/s':>10}{'PEAK':>8}{'UP':>7}{'PEERS':>7}{'RTT':>8}   "
                 f"{'SHARE':<22}  LAST {sw}s")
        tot_link = sum(d["dn"] for d in by_link.values()) or 1
        order = [l["name"] for l in self.links] + sorted(k for k in by_link if k not in {l["name"] for l in self.links})
        for nm in order:
            d = by_link[nm]
            l = next((x for x in self.links if x["name"] == nm), None)
            rtt = f"{sum(d['rtt']) // len(d['rtt'])}ms" if d["rtt"] else "-"
            L.append(f"  {nm:<10}{(l['v4'] if l else '-'):<17}{d['dn'] / MB:>10.2f}{self.link_peak[nm] / MB:>8.1f}"
                     f"{d['up'] / MB:>7.2f}{d['n']:>7}{rtt:>8}   {self.bar(d['dn'] / tot_link, 16)} "
                     f"{d['dn'] / tot_link * 100:4.0f}%  {self.spark(self.link_hist[nm], sw, max(self.link_peak.values() or [1]))}")
        L.append(sl)
        # ---- torrents ----
        nw = max(20, W - 96)
        L.append(f"  {'#':<4}{'NAME':<{nw}} {'SIZE':>9}  {'PROGRESS':<22}{'DOWN':>9}{'UP':>8}{'SEEDS':>7}"
                 f"{'PEERS':>7}{'ETA':>9}  STATE")
        if not stats:
            L.append("  (nothing here yet - press  a  and paste a magnet link)")
        for i, (h, s) in enumerate(zip(self.handles, stats)):
            name = s.name or ("magnet " + str(h.info_hashes().get_best())[:16])
            name = (name[:nw - 2] + "~") if len(name) > nw - 1 else name
            paused = bool(s.flags & lt.torrent_flags.paused)
            state = STATE.get(int(s.state), str(s.state))
            if paused:
                state = "complete" if s.is_finished else "paused"
            if s.errc.value():
                state = "ERROR: " + s.errc.message()[:30]
            left = s.total_wanted - s.total_wanted_done
            eta = self.eta(left / s.download_rate) if s.download_rate > 0 else "--"
            L.append(f" {'>' if i == self.sel else ' '}{i + 1:<4}{name:<{nw}} {self.sz(s.total_wanted):>9}  "
                     f"{self.bar(s.progress, 15)}{s.progress * 100:6.1f}%{s.download_rate / MB:>8.2f}M"
                     f"{s.upload_rate / MB:>7.2f}M{s.num_seeds:>7}{s.num_peers:>7}{eta:>9}  {state}")
        if stats:
            s, h = stats[self.sel], self.handles[self.sel]
            ti = h.torrent_file()
            L.append(f"       selected: {s.num_pieces}/{ti.num_pieces() if ti else '?'} pieces  |  "
                     f"availability {s.distributed_copies:.2f}  |  swarm {s.list_seeds} seeds / {s.list_peers} peers known  |  "
                     f"{s.connect_candidates} to try  |  {len(h.trackers())} trackers  |  {self.sz(s.total_failed_bytes)} bad data")
        L.append(sl)
        L += ["  " + m for m in self.msgs] or ["  "]
        L.append(hl)
        L.append("  [a] add links   [p] pause/resume   [u] upload cap   [x] remove (keeps files)   [up/down] select   "
                 "[q] quit & save")
        sys.stdout.write("\x1b[H" + "\n".join(x[:W].ljust(W) for x in L) + "\n\x1b[J")
        sys.stdout.flush()

    # ===================================================== main loop ====
    def run(self):
        sys.stdout.write("\x1b[?25l\x1b[2J")
        last = 0.0
        try:
            while True:
                self.handle_alerts()
                while msvcrt.kbhit():
                    c = msvcrt.getwch()
                    if c in ("\x00", "\xe0"):
                        k = msvcrt.getwch()
                        if k == "H":
                            self.sel = max(0, self.sel - 1)
                        elif k == "P":
                            self.sel = min(max(0, len(self.handles) - 1), self.sel + 1)
                    elif c.lower() == "q":
                        return
                    elif c.lower() == "a":
                        self.prompt_add()
                    elif c.lower() == "p":
                        self.toggle_pause()
                    elif c.lower() == "x":
                        self.remove_selected()
                    elif c.lower() == "u":
                        self.cycle_up_cap()
                    last = 0.0
                now = time.time()
                if now - last >= 1.0:
                    self.ses.post_session_stats()
                    self.render()
                    last = now
                if now - self.last_link_check > 30:
                    self.recheck_links()
                if now - self.last_resume_save > 120:  # crash safety
                    for h in self.handles:
                        h.save_resume_data(lt.torrent_handle.save_info_dict)
                    self.last_resume_save = now
                time.sleep(0.1)
        except KeyboardInterrupt:
            pass
        finally:
            sys.stdout.write("\x1b[?25h\n")
            print("Saving progress...")
            self.ses.pause()
            self.save_all()
            print("Saved. Run turbolink again to continue where you left off.")


def enable_vt():
    import ctypes
    k = ctypes.windll.kernel32
    h = k.GetStdHandle(-11)
    mode = ctypes.c_uint32()
    if k.GetConsoleMode(h, ctypes.byref(mode)):
        k.SetConsoleMode(h, mode.value | 0x0004)
    sys.stdout.reconfigure(encoding="utf-8")


def main():
    ap = argparse.ArgumentParser(prog="turbolink", description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("links", nargs="*", help="magnet links, .torrent files or URLs")
    ap.add_argument("--save", help="download folder (remembered)")
    ap.add_argument("--from-qbittorrent", action="store_true", help="take over qBittorrent's unfinished torrents")
    ap.add_argument("--port", type=int, default=51413)
    ap.add_argument("--no-pin", action="store_true", help="let Windows/NetMerge route instead of pinning per link")
    ap.add_argument("--seed", action="store_true", help="keep seeding after completion")
    ap.add_argument("--up-limit", type=float, default=None,
                    help="upload cap in MB/s (0 = none). Default 1.5, or the last value set with [u]")
    ap.add_argument("--allow-private", action="store_true", help="allow private-tracker torrents")
    ap.add_argument("--no-extra-trackers", action="store_true")
    ap.add_argument("--ascii", action="store_true", help="plain ASCII bars for old consoles")
    a = ap.parse_args()

    enable_vt()
    print(f"TurboLink {VERSION} - multi-link torrent downloader")
    if a.from_qbittorrent:
        save = os.path.abspath(a.save) if a.save else ask_location(load_cfg().get("save"))
        items = []
    else:
        # 1) where to download   2) what to download
        save = os.path.abspath(a.save) if a.save else ask_location(load_cfg().get("save"))
        os.makedirs(save, exist_ok=True)
        items = []
        for x in a.links:
            items += parse_inputs(x) or [x]
        if not items:
            items = ask_links()
    print("\nDetecting internet links...")
    app = App(a, save)
    for l in app.links:
        print(f"  {l['name']:<9} {l['alias']:<12} {l['v4']:<16} {l.get('v6') or ''}")
    print(f"  + {len(app.trackers)} extra trackers")
    if a.from_qbittorrent:
        app.import_qbittorrent()
    app.add_inputs(items)
    app.run()


if __name__ == "__main__":
    main()
