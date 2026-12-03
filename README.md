# TurboLink

A multi-link BitTorrent downloader for Windows. If your PC has more than one internet connection (Wi-Fi, a USB-tethered phone or two, Ethernet), TurboLink uses all of them at once for one download. It doesn't need a bonding tunnel.

It runs on [libtorrent](https://libtorrent.org) 2.x, the engine inside qBittorrent and Deluge. It's a single Python file, and you control it from a live text dashboard.

```
==============================================================================================================
 TURBOLINK 1.0  |  libtorrent 2.1.3.0  |  PINNED per link  |  3 links  |  DHT 1212 nodes  |  uptime 0:01:00
==============================================================================================================
  DOWN   64.96 MB/s  (  545 Mbps)   avg60  41.39   peak  66.96   |   UP  1.50 MB/s (cap 1.5 MB/s)   |   peers 658
                                                ▁▁▂▂▂▃▃▃▄▄▄▅▅▅▆▆▆▆▇▇▇▇██▇█▇▇▇▇████████▇███████
--------------------------------------------------------------------------------------------------------------
  LINK      ADDRESS           DOWN MB/s    PEAK     UP  PEERS     RTT   SHARE
  Android   10.x.x.x              38.50    40.2   0.70    272   410ms   ██████████░░░░░░   60%
  iPhone    172.20.x.x            13.12    13.7   0.40    147   380ms   ███░░░░░░░░░░░░░   20%
  Wi-Fi     192.168.x.x           13.05    13.5   0.40    249   290ms   ███░░░░░░░░░░░░░   20%
--------------------------------------------------------------------------------------------------------------
  #   NAME                          SIZE  PROGRESS                   DOWN      UP  SEEDS  PEERS      ETA  STATE
 >1   ubuntu-26.04.1-desktop~     6.0 GB  ██████░░░░░░░░░  43.1%   64.96M   1.50M    609    658    0m54s  downloading
```
*(Illustrative layout. The download speeds and peer counts come from the 65 MB/s test run below; the link addresses are masked, and the upload and RTT values were edited to show the default 1.5 MB/s upload cap.)*

## Why

Connection-bonding tools such as NetMerge or Speedify route all traffic through a tunnel. That suits a single big download from one server. A torrent is different: it already opens hundreds of separate connections to different peers. The most efficient move is to spread those connections across your links directly, with no tunnel in between.

TurboLink does three things:

- **Spreads outgoing peer connections across links:** each connection is bound to one network adapter, using libtorrent's `outgoing_interfaces`. Binding by adapter (not by IP address) means each peer gets the right IPv4 or IPv6 address.
- **Gives every link its own listen socket:** tracker announces and the DHT run on every link, and peers can reach you on each link's public IPv6 address.
- **Never listens on `0.0.0.0`:** that would include any tunnel or VPN adapter.

## Results

All tests were on one laptop with three links: an Android USB tether, an iPhone USB tether and home Wi-Fi.

| Test | Average | Peak |
|---|---|---|
| Same engine, routed through a bonding tunnel (NetMerge) | 33.7 MB/s | 36.6 MB/s |
| TurboLink, connections pinned to each link | 53.8 MB/s | 67.1 MB/s |
| TurboLink, final build | ~60–65 MB/s sustained | 67 MB/s |

Each test downloaded the Ubuntu 26.04.1 desktop ISO torrent for 60 seconds. The final build's numbers were checked against Windows' own adapter byte counters.

## Install

You need **Windows 10 or 11** and **Python 3.10+** on your PATH.

```bat
git clone https://github.com/GODOSTROYER/turbolink
cd turbolink
turbolink.cmd
```

On first run, `turbolink.cmd` creates its own virtual environment in `%LOCALAPPDATA%\TurboLink\venv` and installs `libtorrent`. That path is kept short on purpose: libtorrent's DLL fails to load from long paths.

## Use

```bat
turbolink.cmd
```

1. **Download location:** type a folder. It's created if needed, and pressing Enter reuses the last one.
2. **Magnet link(s):** paste magnet links, `.torrent` paths or `.torrent` URLs, then press Enter on an empty line.
3. **It checks the folder for this torrent's files:**
   - **TurboLink's own saved progress in the same folder:** it continues instantly.
   - **Files from qBittorrent or any other client:** it checks every piece, then downloads only what's missing. Unfinished-file extensions (`.!qB`, `.!ut`, `.part`, `.bc!`) are renamed back first.
   - **Nothing there:** it starts fresh.

### Keys

| Key | Action |
|---|---|
| `a` | add more torrents (asks for the folder and links) |
| `p` | pause / resume the selected torrent |
| `u` | cycle the upload cap: 0.5 → 1 → 1.5 → 2 → 3 → 5 MB/s → none |
| `x` | remove the selected torrent from the list (files are kept) |
| `↑` `↓` | select a torrent |
| `q` | quit and save progress (run it again to continue) |

### Options

```
turbolink.cmd --save D:\Downloads "magnet:?xt=..."   skip the questions
turbolink.cmd --from-qbittorrent                     take over qBittorrent's unfinished torrents (exit qBittorrent first)
turbolink.cmd --up-limit 1                           upload cap in MB/s (0 = none; default 1.5, or the last value set with u)
turbolink.cmd --seed                                 keep seeding after a download completes (default: stop)
turbolink.cmd --no-pin                               don't pin to links; let Windows route (for comparison)
turbolink.cmd --allow-private                        allow private-tracker torrents (skipped by default)
turbolink.cmd --no-extra-trackers                    don't add the public tracker list
turbolink.cmd --ascii                                plain ASCII bars for old consoles
```

## Tips

- **Watch the RTT column.** Phone uplinks are small. If uploads fill them, ping climbs to several seconds and downloads collapse. That's why upload is capped at 1.5 MB/s by default. If ping is above about 1 s, press `u` to lower the cap.
- **Mobile data:** tethered links can go through gigabytes quickly. By default TurboLink stops uploading when a download completes.
- **Never run two clients on the same files.** TurboLink refuses to add a torrent that a running qBittorrent also has.
- **Private trackers** usually forbid one account appearing from several IPs, so private torrents are skipped unless you pass `--allow-private`.
- **Links can come and go.** TurboLink checks for added or removed adapters every 30 seconds and adjusts.

## How it's tuned

Notable libtorrent settings in `base_settings()`:

| Setting | Value | Why |
|---|---|---|
| `connections_limit` | 1500 | Above this, phone NAT tables start to struggle |
| `allow_multiple_connections_per_ip` | on | Many peers share carrier-NAT addresses |
| `choking_algorithm` | rate-based | Upload slots go to the peers that send the most |
| `request_queue_time` | 3 s | Matches high-latency mobile links |
| `max_out_request_queue` | 1500 | Same reason |
| `max_queued_disk_bytes` | 64 MiB | The 1 MiB default stalls around 50 MB/s |
| `announce_to_all_trackers` | on | More peers, found faster |
| `announce_to_all_tiers` | on | Same |
| `num_want` | 1000 | Same |
| Extra trackers | public list | Same |

## Legal

TurboLink is a general-purpose BitTorrent client. Only download content you have the right to download.

## License

MIT. See [LICENSE](LICENSE). libtorrent is BSD-licensed.
