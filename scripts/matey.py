#!/usr/bin/env python3
"""
matey -- a cozy terminal dashboard for the box that runs this stack.

Run it on the Linux host itself or over SSH:

    matey            live view, q or Ctrl+C to leave
    matey --once     print one frame and exit (handy in `ssh host matey --once`)
    matey --plain    ASCII-only faces and bars (automatic on the bare Linux console)

Shows who is watching what on Jellyfin (and whether it is direct play or a transcode),
CPU / memory / GPU, network throughput and latency, the NFS-backed storage, every
container's state, the Sonarr/Radarr queues, and whether the public hostnames are
actually reachable from the internet side.

Host-only, read-only, and deliberately NOT part of the `dashboard` container: it reads
the machine it runs on (psutil, nvidia-smi, docker ps), so it has to run there. Needs
`python3-rich` and `python3-psutil` from apt. Reads the repo's .env for the Jellyfin key
and the storage paths; every panel degrades to a quiet "..." if its source is missing.
"""

import argparse
import datetime as dt
import ipaddress
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.request
from collections import deque
from pathlib import Path

try:
    import psutil
    from rich import box
    from rich.align import Align
    from rich.console import Console, Group
    from rich.layout import Layout
    from rich.live import Live
    from rich.panel import Panel
    from rich.table import Table
    from rich.text import Text
except ImportError as e:   # pragma: no cover
    sys.exit(f"matey needs python3-rich and python3-psutil ({e}).\n"
             f"  sudo apt install python3-rich python3-psutil")

REPO = Path(__file__).resolve().parent.parent

# Pastel palette. Truecolor where the terminal has it; rich downgrades on its own.
PINK, LAV, MINT, PEACH, SKY, LEMON, ROSE, DIM = (
    "#ff9ecb", "#c9a7ff", "#9af0c8", "#ffc79a", "#9ad1ff", "#fff09a", "#ff7a90", "grey50")

SPARK = "▁▂▃▄▅▆▇█"
SPARK_PLAIN = "_.-=+*#@"


# ----------------------------------------------------------------------------- config
def read_env(path):
    env = {}
    try:
        for line in Path(path).read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip().strip('"').strip("'")
    except OSError:
        pass
    return env


def xml_api_key(path):
    try:
        m = re.search(r"<ApiKey>(.*?)</ApiKey>", Path(path).read_text(errors="replace"))
        return m.group(1) if m else ""
    except OSError:
        return ""


class Cfg:
    def __init__(self, plain):
        env = read_env(REPO / ".env")
        g = lambda k, d="": os.environ.get("MATEY_" + k) or env.get(k) or d   # noqa: E731
        self.plain = plain
        self.domain = g("DOMAIN")
        self.jellyfin_url = os.environ.get("MATEY_JELLYFIN_URL", "http://localhost:8096")
        self.jellyfin_key = g("JELLYFIN_API_KEY")
        config_root = g("CONFIG_ROOT")
        self.sonarr = ("http://localhost:8989", xml_api_key(f"{config_root}/sonarr/config.xml"))
        self.radarr = ("http://localhost:7878", xml_api_key(f"{config_root}/radarr/config.xml"))
        self.disks = [("system", "/")]
        for label, key in (("tv + downloads", "MEDIA_ROOT"), ("movies", "MOVIES_ROOT"), ("roms", "ROMS_ROOT")):
            if g(key) and g(key) not in [p for _, p in self.disks]:
                self.disks.append((label, g(key)))
        self.public_hosts = [h for h in (
            f"watch.{self.domain}", self.domain, f"stats.{self.domain}") if self.domain]


# ------------------------------------------------------------------------------ state
class State:
    """Everything the collectors learn, read by the renderer. Plain attribute swaps
    of whole objects, so no locking: the GIL makes each assignment atomic."""

    def __init__(self):
        self.cpu = []            # per-core percent
        self.cpu_hist = deque(maxlen=60)
        self.mem = None
        self.swap = None
        self.load = (0, 0, 0)
        self.cpu_temp = None
        self.iface = None
        self.rx_hist = deque(maxlen=60)
        self.tx_hist = deque(maxlen=60)
        self.net_total = (0, 0)
        self.gpu = None
        self.gpu_error = None
        self.sessions = None     # None = not asked yet / unreachable
        self.jf_error = ""
        self.jf_info = {}
        self.counts = {}
        self.latest = []
        self.containers = None
        self.stats = {}
        self.disks = {}
        self.pings = {}
        self.queues = {}
        self.public = {}
        self.boot = psutil.boot_time()


def http_json(url, headers=None, timeout=4):
    req = urllib.request.Request(url, headers=headers or {})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def run(cmd, timeout=6):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


def default_iface():
    try:
        for line in Path("/proc/net/route").read_text().splitlines()[1:]:
            f = line.split()
            if f[1] == "00000000":
                return f[0]
    except (OSError, IndexError):
        pass
    return None


def default_gateway():
    m = re.search(r"default via (\S+)", run(["ip", "route"]))
    return m.group(1) if m else None


def nfs_servers():
    out = []
    try:
        for line in Path("/proc/mounts").read_text().splitlines():
            src, _mnt, fstype = line.split()[:3]
            if fstype.startswith("nfs") and ":" in src and src.split(":")[0] not in out:
                out.append(src.split(":")[0])
    except OSError:
        pass
    return out


# ------------------------------------------------------------------------- collectors
def every(seconds, stop, fn):
    def loop():
        while not stop.is_set():
            try:
                fn()
            except Exception:   # a broken source must never take the board down
                pass
            stop.wait(seconds)
    t = threading.Thread(target=loop, daemon=True)
    t.start()
    return t


def collect_sys(st):
    last = {"t": None, "rx": 0, "tx": 0}
    psutil.cpu_percent(percpu=True)

    def tick():
        st.cpu = psutil.cpu_percent(percpu=True)
        st.cpu_hist.append(sum(st.cpu) / max(1, len(st.cpu)))
        st.mem, st.swap, st.load = psutil.virtual_memory(), psutil.swap_memory(), os.getloadavg()
        temps = psutil.sensors_temperatures() if hasattr(psutil, "sensors_temperatures") else {}
        core = temps.get("coretemp") or temps.get("k10temp") or []
        st.cpu_temp = max((t.current for t in core), default=None)
        st.iface = st.iface or default_iface()
        io = psutil.net_io_counters(pernic=True).get(st.iface)
        now = time.time()
        if io:
            if last["t"]:
                span = max(0.001, now - last["t"])
                st.rx_hist.append((io.bytes_recv - last["rx"]) / span)
                st.tx_hist.append((io.bytes_sent - last["tx"]) / span)
            last.update(t=now, rx=io.bytes_recv, tx=io.bytes_sent)
            st.net_total = (io.bytes_recv, io.bytes_sent)
    return tick


def collect_gpu(st):
    fields = ("name,utilization.gpu,utilization.encoder,utilization.decoder,memory.used,"
              "memory.total,temperature.gpu,power.draw,fan.speed,encoder.stats.sessionCount")

    def tick():
        if not shutil.which("nvidia-smi"):
            return
        out = run(["nvidia-smi", f"--query-gpu={fields}", "--format=csv,noheader,nounits"]).strip()
        if not out:
            return
        vals = [v.strip() for v in out.splitlines()[0].split(",")]
        if len(vals) == len(fields.split(",")):
            st.gpu, st.gpu_error = dict(zip(fields.split(","), vals)), None
        else:
            # nvidia-smi printed an error instead of the CSV row. Seen live: "Failed to
            # initialize NVML: Driver/library version mismatch" after unattended-upgrades
            # replaced the driver's userspace libraries under a loaded kernel module.
            st.gpu, st.gpu_error = None, out.splitlines()[0][:70]
    return tick


def collect_jellyfin(st, cfg):
    hdr = {"Authorization": f'MediaBrowser Token="{cfg.jellyfin_key}"'}
    slow = {"n": 0}

    def tick():
        if not cfg.jellyfin_key:
            st.jf_error = "no JELLYFIN_API_KEY in .env"
            return
        try:
            sessions = http_json(cfg.jellyfin_url + "/Sessions?ActiveWithinSeconds=180", hdr)
            st.sessions = [s for s in sessions if s.get("NowPlayingItem")]
            st.jf_error = ""
        except Exception as e:
            st.sessions, st.jf_error = None, type(e).__name__
            return
        if slow["n"] % 20 == 0:   # the slow tier: once a minute
            st.counts = http_json(cfg.jellyfin_url + "/Items/Counts", hdr)
            st.jf_info = http_json(cfg.jellyfin_url + "/System/Info", hdr)
            st.latest = http_json(
                cfg.jellyfin_url + "/Items?SortBy=DateCreated&SortOrder=Descending&Recursive=true"
                "&IncludeItemTypes=Movie,Episode&Limit=6&Fields=DateCreated", hdr).get("Items", [])
        slow["n"] += 1
    return tick


def collect_docker(st):
    def tick():
        rows = []
        for line in run(["docker", "ps", "-a", "--format", "{{json .}}"]).splitlines():
            try:
                rows.append(json.loads(line))
            except ValueError:
                pass
        if rows:
            st.containers = sorted(rows, key=lambda r: r.get("Names", ""))
    return tick


def collect_docker_stats(st):
    def tick():
        out = {}
        for line in run(["docker", "stats", "--no-stream", "--format", "{{json .}}"], timeout=15).splitlines():
            try:
                r = json.loads(line)
                out[r["Name"]] = (float(r["CPUPerc"].rstrip("%")), r["MemUsage"].split("/")[0].strip())
            except (ValueError, KeyError):
                pass
        if out:
            st.stats = out
    return tick


def collect_disks(st, cfg):
    def tick():
        for label, path in cfg.disks:
            box_ = {}

            def probe(p=path, b=box_):
                b["mounted"] = os.path.ismount(p) or p == "/"
                b["usage"] = shutil.disk_usage(p)
            t = threading.Thread(target=probe, daemon=True)
            t.start()
            t.join(5)   # a dead NFS server hangs statvfs forever; don't hang with it
            st.disks[label] = (path, box_.get("mounted"), box_.get("usage"), t.is_alive())
    return tick


def collect_pings(st):
    targets = {}

    def tick():
        if not targets:
            gw = default_gateway()
            if gw:
                targets["router"] = gw
            for i, host in enumerate(nfs_servers()):
                targets["nas" if i == 0 else f"nas{i + 1}"] = host
            targets["internet"] = "1.1.1.1"
        for name, host in list(targets.items()):
            m = re.search(r"time=([\d.]+)", run(["ping", "-c", "1", "-W", "1", host], timeout=3))
            hist = st.pings.setdefault(name, deque(maxlen=30))
            hist.append(float(m.group(1)) if m else None)
    return tick


def collect_queues(st, cfg):
    def tick():
        for name, (base, key) in (("sonarr", cfg.sonarr), ("radarr", cfg.radarr)):
            if not key:
                continue
            try:
                q = http_json(f"{base}/api/v3/queue?pageSize=1", {"X-Api-Key": key})
                w = http_json(f"{base}/api/v3/wanted/missing?pageSize=1", {"X-Api-Key": key})
                st.queues[name] = (q.get("totalRecords", 0), w.get("totalRecords", 0))
            except Exception:
                st.queues[name] = None
    return tick


def collect_public(st, cfg):
    """Are the public hostnames reachable from OUTSIDE? A LAN request goes straight to
    Caddy and proves nothing about the router's port forward (README, "The pinned Caddy
    MAC"), so this goes in through a Cloudflare edge address instead."""
    def tick():
        if not cfg.public_hosts or not shutil.which("curl"):
            return
        try:
            ans = http_json(f"https://1.1.1.1/dns-query?name={cfg.public_hosts[0]}&type=A",
                            {"accept": "application/dns-json"}).get("Answer", [])
            edge = next(a["data"] for a in ans if a.get("type") == 1)
        except Exception:
            return
        for host in cfg.public_hosts:
            code = run(["curl", "-s", "-o", "/dev/null", "-m", "8", "-w", "%{http_code}",
                        "--resolve", f"{host}:443:{edge}", f"https://{host}/"], timeout=10).strip()
            st.public[host] = code or "000"
    return tick


# -------------------------------------------------------------------------- rendering
def human(n, unit="B", base=1024.0):
    for u in ("", "K", "M", "G", "T"):
        if abs(n) < base:
            return f"{n:.0f} {u}{unit}" if u in ("", "K") else f"{n:.1f} {u}{unit}"
        n /= base
    return f"{n:.1f} P{unit}"


def rate(bps):
    return human(bps * 8, "b/s", 1000.0)


def heat(pct):
    return MINT if pct < 60 else LEMON if pct < 80 else PEACH if pct < 92 else ROSE


def bar(pct, width, cfg, color=None):
    pct = max(0.0, min(100.0, pct))
    full = int(round(width * pct / 100))
    fill, empty = ("#", "-") if cfg.plain else ("━", "━")
    t = Text()
    t.append(fill * full, style=color or heat(pct))
    t.append(empty * (width - full), style="grey23")
    return t


def spark(values, width, cfg, color):
    chars = SPARK_PLAIN if cfg.plain else SPARK
    vals = [v or 0 for v in list(values)[-width:]]
    if not vals:
        return Text(" " * width)
    top = max(max(vals), 1e-9)
    s = "".join(chars[min(len(chars) - 1, int(v / top * (len(chars) - 1) + 0.5))] for v in vals)
    return Text(s.rjust(width), style=color)


def panel(body, title, color, cfg, subtitle=None):
    return Panel(body, title=Text(f" {title} ", style=f"bold {color}"), title_align="left",
                 subtitle=Text(f" {subtitle} ", style=DIM) if subtitle else None, subtitle_align="right",
                 border_style=color, box=box.ASCII if cfg.plain else box.ROUNDED, padding=(0, 1))


def ticks_to_clock(ticks):
    s = int((ticks or 0) / 10_000_000)
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60}:{s % 60:02d}"


def item_title(item):
    if item.get("Type") == "Episode":
        se = "S%02dE%02d" % (item.get("ParentIndexNumber") or 0, item.get("IndexNumber") or 0)
        return f"{item.get('SeriesName', '?')} {se}", item.get("Name", "")
    year = f" ({item['ProductionYear']})" if item.get("ProductionYear") else ""
    return f"{item.get('Name', '?')}{year}", ""


def is_home(addr):
    try:
        return ipaddress.ip_address((addr or "").split("%")[0]).is_private
    except ValueError:
        return True


def problems(st, cfg):
    out = []
    for c in st.containers or []:
        status = c.get("Status", "")
        if c.get("State") != "running" or "unhealthy" in status:
            out.append(f"{c.get('Names')} is {c.get('State')}")
    for label, (path, mounted, usage, hung) in st.disks.items():
        if hung:
            out.append(f"{label} is not answering")
        elif mounted is False:
            out.append(f"{label} is not mounted")
        elif usage and usage.used / usage.total > 0.95:
            out.append(f"{label} is nearly full")
    for host, code in st.public.items():
        if not code.startswith(("2", "3")) and code != "401":
            out.append(f"{host} unreachable from outside ({code})")
    if st.sessions is None and st.jf_error:
        out.append(f"jellyfin: {st.jf_error}")
    return out


def mood(st, cfg, issues):
    faces = {
        "sad": ("(T_T)", "(╥﹏╥)"), "hot": ("(>_<)", "(；´Д｀)"), "party": ("\\(^o^)/", "(ﾉ◕ヮ◕)ﾉ*:･ﾟ✧"),
        "work": ("(o_o)9", "(•̀ᴗ•́)و"), "sleep": ("(-_-) zzZ", "(￣o￣) zzZ"), "cozy": ("(^_^)", "(◕‿◕)"),
    }
    f = lambda k: faces[k][0 if cfg.plain else 1]   # noqa: E731
    n = len(st.sessions or [])
    transcodes = sum(1 for s in st.sessions or []
                     if (s.get("TranscodingInfo") or {}).get("IsVideoDirect") is False)
    gpu_temp = float(st.gpu["temperature.gpu"]) if st.gpu and st.gpu.get("temperature.gpu", "").replace(".", "").isdigit() else 0
    if issues:
        return f("sad"), ROSE, issues[0] + (f"  (+{len(issues) - 1} more)" if len(issues) > 1 else "")
    if (st.cpu_temp or 0) > 88 or gpu_temp > 85:
        return f("hot"), PEACH, "running hot in here"
    if transcodes:
        return f("work"), LAV, f"crunching frames for {transcodes} stream{'s' * (transcodes > 1)}"
    if n:
        return f("party"), PINK, f"{n} {'person is' if n == 1 else 'people are'} watching"
    if dt.datetime.now().hour < 6:
        return f("sleep"), SKY, "everyone's asleep. shh."
    return f("cozy"), MINT, "all cozy, nothing to report"


def render_header(st, cfg, issues):
    face, color, line = mood(st, cfg, issues)
    up = int(time.time() - st.boot)
    uptime = f"{up // 86400}d {up % 86400 // 3600}h {up % 3600 // 60}m"
    ship = ["    |\\      ", "   _|_\\__   ", "~~~\\_____/~~"] if cfg.plain else \
           ["     ⛵     ", "  ~ ~ ~ ~ ~ ", "            "]
    left = Text()
    left.append(ship[0] + "\n", style=SKY)
    left.append(ship[1], style=SKY)
    left.append("  arr-matey", style=f"bold {PINK}")
    left.append(f"  on {os.uname().nodename}\n", style=LAV)
    left.append(ship[2], style=SKY)
    mid = Text(justify="center")
    mid.append(f"\n{face}\n", style=f"bold {color}")
    mid.append(line, style=color)
    right = Text(justify="right")
    right.append(dt.datetime.now().strftime("%a %d %b  %H:%M:%S") + "\n", style=f"bold {LEMON}")
    right.append(f"up {uptime}\n", style=DIM)
    jf = st.jf_info.get("Version")
    right.append(f"jellyfin {jf}" if jf else "", style=DIM)
    g = Table.grid(expand=True)
    g.add_column(ratio=3)
    g.add_column(ratio=4)
    g.add_column(ratio=3)
    g.add_row(left, mid, right)
    return g


def render_now_playing(st, cfg):
    if st.sessions is None:
        body = Text(f"can't reach jellyfin ({st.jf_error or '...'})", style=ROSE if st.jf_error else DIM)
        return panel(Align.center(body, vertical="middle"), "now playing", PINK, cfg)
    if not st.sessions:
        quiet = "nobody is watching right now  (^_^)" if cfg.plain else "nobody is watching right now  ♪(´▽｀)"
        return panel(Align.center(Text(quiet, style=DIM), vertical="middle"), "now playing", PINK, cfg)
    blocks = []
    for s in st.sessions:
        item, ps, ti = s["NowPlayingItem"], s.get("PlayState") or {}, s.get("TranscodingInfo") or {}
        title, sub = item_title(item)
        head = Text()
        head.append(("|| " if cfg.plain else "⏸ ") if ps.get("IsPaused") else ("> " if cfg.plain else "▶ "),
                    style=LEMON if ps.get("IsPaused") else MINT)
        head.append(title, style=f"bold {PINK}")
        if sub:
            head.append(f"  {sub}", style="white")
        who = Text()
        who.append(s.get("UserName", "?"), style=f"bold {LAV}")
        who.append(f" on {s.get('DeviceName') or s.get('Client', '?')}", style=DIM)
        who.append("  home" if is_home(s.get("RemoteEndPoint")) else "  away", style=SKY)
        how = Text()
        if ti and ti.get("IsVideoDirect") is False:
            hw = ti.get("HardwareAccelerationType")
            how.append("transcoding", style=f"bold {PEACH}")
            how.append(f" to {ti.get('VideoCodec', '?')}" + (f" on the {hw}" if hw and hw != "none" else " on the CPU"),
                       style=PEACH)
            why = ", ".join(re.sub(r"(?<!^)(?=[A-Z])", " ", r).lower() for r in (ti.get("TranscodeReasons") or [])[:2])
            if why:
                how.append(f"  ({why})", style=DIM)
        elif ti:
            how.append("remuxing", style=LEMON)
            how.append("  video untouched, audio or container converted", style=DIM)
        else:
            how.append("direct play", style=f"bold {MINT}")
        if ti.get("Bitrate"):
            how.append(f"  {rate(ti['Bitrate'] / 8)}", style=DIM)
        total, pos = item.get("RunTimeTicks") or 0, ps.get("PositionTicks") or 0
        prog = Text()
        prog.append_text(bar(100 * pos / total if total else 0, 34, cfg, PINK))
        prog.append(f"  {ticks_to_clock(pos)} / {ticks_to_clock(total)}", style=DIM)
        blocks.append(Group(head, who, how, prog))
        blocks.append(Text(""))
    return panel(Group(*blocks[:-1]), "now playing", PINK, cfg, subtitle=f"{len(st.sessions)} stream(s)")


def render_library(st, cfg):
    t = Table.grid(padding=(0, 1))
    t.add_column(justify="right", style=f"bold {LEMON}")
    t.add_column(style="white")
    for key, label in (("MovieCount", "movies"), ("SeriesCount", "shows"), ("EpisodeCount", "episodes")):
        t.add_row(f"{st.counts[key]:,}" if key in st.counts else "...", label)
    recent = Text()
    recent.append("\nfresh arrivals\n", style=f"bold {LAV}")
    for item in st.latest[:5]:
        title, _ = item_title(item)
        recent.append(("* " if cfg.plain else "✦ "), style=PINK)
        recent.append(title + "\n", style="white")
    if not st.latest:
        recent.append("...", style=DIM)
    return panel(Group(t, recent), "library", LAV, cfg)


def render_cpu(st, cfg):
    body = Table.grid(padding=(0, 1))
    body.add_column(style=DIM)
    body.add_column()
    body.add_column(justify="right")
    for i, pct in enumerate(st.cpu):
        body.add_row(f"{i:>2}", bar(pct, 16, cfg), Text(f"{pct:3.0f}%", style=heat(pct)))
    foot = Text()
    foot.append_text(spark(st.cpu_hist, 22, cfg, SKY))
    foot.append(f"\nload {st.load[0]:.2f} {st.load[1]:.2f} {st.load[2]:.2f}", style=DIM)
    if st.cpu_temp is not None:
        foot.append(f"   {st.cpu_temp:.0f}°C", style=heat(st.cpu_temp))
    return panel(Group(body, foot), "cpu", SKY, cfg)


def render_mem_gpu(st, cfg):
    t = Table.grid(padding=(0, 1))
    t.add_column(style=DIM)
    t.add_column()
    t.add_column(justify="right")
    if st.mem:
        t.add_row("ram", bar(st.mem.percent, 16, cfg), Text(f"{human(st.mem.used)} / {human(st.mem.total)}", style="white"))
        if st.swap and st.swap.total:
            t.add_row("swap", bar(st.swap.percent, 16, cfg), Text(f"{human(st.swap.used)} / {human(st.swap.total)}", style="white"))
    g = st.gpu
    if g:
        num = lambda k: float(g[k]) if re.fullmatch(r"[\d.]+", g.get(k, "")) else 0.0   # noqa: E731
        t.add_row("", Text(""), Text(""))
        t.add_row("gpu", bar(num("utilization.gpu"), 16, cfg), Text(f"{num('utilization.gpu'):.0f}%", style="white"))
        t.add_row("encode", bar(num("utilization.encoder"), 16, cfg, PINK), Text(f"{num('utilization.encoder'):.0f}%", style="white"))
        t.add_row("decode", bar(num("utilization.decoder"), 16, cfg, LAV), Text(f"{num('utilization.decoder'):.0f}%", style="white"))
        t.add_row("vram", bar(100 * num("memory.used") / max(1, num("memory.total")), 16, cfg),
                  Text(f"{num('memory.used') / 1024:.1f} / {num('memory.total') / 1024:.0f} GB", style="white"))
        foot = Text(f"{g['name'].replace('NVIDIA GeForce ', '')}   ", style=DIM)
        foot.append(f"{num('temperature.gpu'):.0f}°C", style=heat(num("temperature.gpu")))
        foot.append(f"   {num('power.draw'):.0f} W   {int(num('encoder.stats.sessionCount'))} encode session(s)", style=DIM)
        return panel(Group(t, Text(""), foot), "memory + gpu", MINT, cfg)
    if st.gpu_error:
        return panel(Group(t, Text(""), Text("gpu: " + st.gpu_error, style="bold red")), "memory + gpu", MINT, cfg)
    return panel(t, "memory", MINT, cfg)


def render_net(st, cfg):
    rx = st.rx_hist[-1] if st.rx_hist else 0
    tx = st.tx_hist[-1] if st.tx_hist else 0
    t = Table.grid(padding=(0, 1))
    t.add_column(style=DIM)
    t.add_column()
    t.add_column(justify="right")
    t.add_row("down", spark(st.rx_hist, 20, cfg, MINT), Text(rate(rx), style=f"bold {MINT}"))
    t.add_row("up", spark(st.tx_hist, 20, cfg, PINK), Text(rate(tx), style=f"bold {PINK}"))
    foot = Text(f"{st.iface or '?'}   total {human(st.net_total[0])} down, {human(st.net_total[1])} up\n", style=DIM)
    p = Table.grid(padding=(0, 1))
    p.add_column(style=DIM)
    p.add_column()
    p.add_column(justify="right")
    for name, hist in st.pings.items():
        last = hist[-1] if hist else None
        lost = sum(1 for v in hist if v is None)
        col = ROSE if last is None else MINT if last < 20 else LEMON if last < 80 else PEACH
        label = "no reply" if last is None else f"{last:.1f} ms"
        if lost and last is not None:
            label += f"  {lost} lost"
        p.add_row(name, spark([v if v is not None else 0 for v in hist], 14, cfg, col), Text(label, style=col))
    pub = Text()
    if st.public:
        pub.append("\nfrom the internet  ", style=DIM)
        for host, code in st.public.items():
            ok = code.startswith(("2", "3")) or code == "401"
            pub.append(("ok " if cfg.plain else "● ") if ok else ("XX " if cfg.plain else "● "), style=MINT if ok else ROSE)
            pub.append(host.split(".")[0] if host != cfg.domain else "apex", style="white" if ok else ROSE)
            pub.append("  ")
    return panel(Group(t, foot, p, pub), "network", PEACH, cfg)


def render_disks(st, cfg):
    t = Table.grid(padding=(0, 1))
    t.add_column(style="white")
    t.add_column()
    t.add_column(justify="right")
    for label, _path in cfg.disks:
        path, mounted, usage, hung = st.disks.get(label, (None, None, None, False))
        if hung:
            t.add_row(label, Text("not answering", style=ROSE), Text(""))
        elif mounted is False:
            t.add_row(label, Text("NOT MOUNTED", style=f"bold {ROSE}"), Text(""))
        elif usage:
            pct = 100 * usage.used / usage.total
            t.add_row(label, bar(pct, 14, cfg), Text(f"{human(usage.free)} free", style=heat(pct)))
        else:
            t.add_row(label, Text("...", style=DIM), Text(""))
    q = Text()
    if st.queues:
        q.append("\n")
        for name, val in st.queues.items():
            q.append(f"{name}  ", style=f"bold {LAV}")
            q.append("not answering\n" if val is None else f"{val[0]:,} in queue, {val[1]:,} wanted\n",
                     style=ROSE if val is None else "white")
    return panel(Group(t, q), "storage + queues", LEMON, cfg)


def render_containers(st, cfg):
    if st.containers is None:
        return panel(Text("...", style=DIM), "containers", LAV, cfg)
    t = Table.grid(padding=(0, 1), expand=True)
    t.add_column()
    t.add_column(justify="right", style=DIM)
    t.add_column(justify="right", style=DIM)
    up = 0
    for c in st.containers:
        status, state = c.get("Status", ""), c.get("State")
        good = state == "running" and "unhealthy" not in status
        warn = state in ("restarting", "created") or "starting" in status
        up += good
        dot = Text(("o " if cfg.plain else "● "), style=MINT if good and not warn else LEMON if warn else ROSE)
        dot.append(c.get("Names", "?"), style="white" if good else ROSE)
        if not good:
            dot.append(f"  {state}", style=ROSE)
        cpu, mem = st.stats.get(c.get("Names"), (None, ""))
        t.add_row(dot, f"{cpu:.0f}%" if cpu is not None else "", mem.replace("iB", "").replace("B", ""))
    return panel(t, "containers", LAV, cfg, subtitle=f"{up}/{len(st.containers)} happy")


def render(st, cfg, size):
    width, height = size
    issues = problems(st, cfg)
    # Now-playing takes what its streams need (5 lines each) and no more, so an idle
    # evening doesn't spend a third of the screen on an empty box.
    playing = max(7, min(height - 18, 5 * len(st.sessions or []) + 2))
    root = Layout()
    root.split_column(Layout(render_header(st, cfg, issues), name="head", size=4), Layout(name="body"))
    if width >= 120:
        root["body"].split_row(Layout(name="a", ratio=5), Layout(name="b", ratio=4), Layout(name="c", ratio=4))
        root["a"].split_column(Layout(render_now_playing(st, cfg), size=playing), Layout(render_net(st, cfg)))
        root["b"].split_column(Layout(render_cpu(st, cfg), size=len(st.cpu) + 5), Layout(render_mem_gpu(st, cfg)))
        root["c"].split_column(Layout(render_containers(st, cfg), ratio=3), Layout(render_disks(st, cfg), ratio=2),
                               Layout(render_library(st, cfg), ratio=2))
    else:
        root["body"].split_row(Layout(name="a"), Layout(name="b"))
        root["a"].split_column(Layout(render_now_playing(st, cfg), ratio=3), Layout(render_net(st, cfg), ratio=2),
                               Layout(render_disks(st, cfg), ratio=2))
        root["b"].split_column(Layout(render_mem_gpu(st, cfg), ratio=2), Layout(render_containers(st, cfg), ratio=3))
    return root


# ------------------------------------------------------------------------------- main
def watch_keys(stop):
    """q / Q / Esc leaves. Raw-ish stdin, restored on the way out."""
    if not sys.stdin.isatty():
        return None
    import select
    import termios
    import tty
    fd = sys.stdin.fileno()
    saved = termios.tcgetattr(fd)
    tty.setcbreak(fd)

    def loop():
        while not stop.is_set():
            if select.select([sys.stdin], [], [], 0.2)[0] and sys.stdin.read(1) in ("q", "Q", "\x1b"):
                stop.set()
    threading.Thread(target=loop, daemon=True).start()
    return lambda: termios.tcsetattr(fd, termios.TCSADRAIN, saved)


def main():
    ap = argparse.ArgumentParser(description="A cozy terminal dashboard for this media box.")
    ap.add_argument("--once", action="store_true", help="print one frame and exit")
    ap.add_argument("--plain", action="store_true", help="ASCII-only (automatic on the Linux console)")
    args = ap.parse_args()
    plain = args.plain or os.environ.get("TERM") == "linux" or "UTF" not in (
        os.environ.get("LC_ALL") or os.environ.get("LC_CTYPE") or os.environ.get("LANG") or "").upper()
    cfg, st, stop = Cfg(plain), State(), threading.Event()

    for seconds, fn in (
        (1, collect_sys(st)), (2, collect_gpu(st)), (3, collect_jellyfin(st, cfg)),
        (5, collect_docker(st)), (10, collect_docker_stats(st)), (30, collect_disks(st, cfg)),
        (5, collect_pings(st)), (20, collect_queues(st, cfg)), (60, collect_public(st, cfg)),
    ):
        every(seconds, stop, fn)

    console = Console()
    if not args.once and not sys.stdout.isatty():
        # `ssh host matey` without -t has no terminal to draw a live screen on, and
        # would otherwise sit there blank. Show one frame and say how to get the live one.
        args.once = True
        print("no terminal here, so this is a single frame. for the live view: ssh -t <host> matey\n")
    if args.once:
        time.sleep(6)   # one pass of the slower collectors
        size = (console.size.width if sys.stdout.isatty() else 150, 46)
        Console(width=size[0], height=size[1], force_terminal=True).print(render(st, cfg, size))
        return
    restore = watch_keys(stop)
    try:
        with Live(console=console, screen=True, refresh_per_second=2, transient=True) as live:
            while not stop.is_set():
                live.update(render(st, cfg, console.size))
                stop.wait(0.5)
    except KeyboardInterrupt:
        pass
    finally:
        stop.set()
        if restore:
            restore()
    print("fair winds  (^_^)/" if plain else "fair winds  (｡•̀ᴗ-)✧")


if __name__ == "__main__":
    main()
