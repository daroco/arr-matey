"""
Jellyfin client -- login, plus the admin-only /streams page's needs (now_playing and the
remote-control calls at the bottom). Login exists so the dashboard's own login form can validate credentials the same
way Seerr does (see Seerr's auth.js: it forwards the submitted username/password
straight to this exact endpoint and trusts Jellyfin's answer -- credential delegation,
not real SSO). Endpoint shape confirmed live during Phase 0: POST /Users/AuthenticateByName
requires an X-Emby-Authorization header identifying the calling client (no pre-shared
API key needed for login itself) and a {"Username", "Pw"} JSON body; a bad login is a
plain 401.
"""

import ipaddress
import re

import requests

AUTH_HEADER = 'MediaBrowser Client="acquisitions-dashboard", Device="dashboard", DeviceId="acquisitions-dashboard", Version="1.0.0"'


class JellyfinAuthError(Exception):
    pass


def authenticate(base_url, username, password):
    """Returns the parsed User dict (includes Policy.IsAdministrator) and AccessToken
    on success. Raises JellyfinAuthError on bad credentials or any request failure --
    callers should show a generic "login failed" rather than distinguishing "server
    unreachable" from "bad password" to a public login form, to avoid leaking which
    failure mode occurred to an unauthenticated caller."""
    try:
        r = requests.post(
            f"{base_url}/Users/AuthenticateByName",
            headers={"X-Emby-Authorization": AUTH_HEADER, "Content-Type": "application/json"},
            json={"Username": username, "Pw": password},
            timeout=15,
        )
    except requests.RequestException as e:
        raise JellyfinAuthError(f"could not reach Jellyfin: {e}") from e
    if r.status_code != 200:
        raise JellyfinAuthError("invalid username or password")
    data = r.json()
    return data["User"], data.get("AccessToken", "")


def _clock(ticks):
    s = int((ticks or 0) / 10_000_000)   # Jellyfin ticks are 100 ns
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}" if s >= 3600 else f"{s // 60}:{s % 60:02d}"


def _is_home(addr):
    try:
        ip = ipaddress.ip_address((addr or "").split("%")[0])
        # ::ffff:8.8.8.8 is the IPv4 address 8.8.8.8; judged as IPv6 it reads "private".
        ip = getattr(ip, "ipv4_mapped", None) or ip
        return ip.is_private
    except ValueError:
        return True


def _stream(s):
    item = s["NowPlayingItem"]
    ps = s.get("PlayState") or {}
    ti = s.get("TranscodingInfo") or {}
    if item.get("Type") == "Episode":
        title = "%s S%02dE%02d" % (item.get("SeriesName", "?"), item.get("ParentIndexNumber") or 0,
                                   item.get("IndexNumber") or 0)
        sub = item.get("Name", "")
    else:
        title = item.get("Name", "?") + (f" ({item['ProductionYear']})" if item.get("ProductionYear") else "")
        sub = ""
    # Same three-way split scripts/matey.py draws: no TranscodingInfo = direct play;
    # TranscodingInfo with the video stream untouched = remux; otherwise a real transcode.
    if ti and ti.get("IsVideoDirect") is False:
        method = "transcode"
        hw = ti.get("HardwareAccelerationType")
        detail = "to %s on the %s" % (ti.get("VideoCodec", "?"), hw if hw and hw != "none" else "CPU")
        reasons = ", ".join(re.sub(r"(?<!^)(?=[A-Z])", " ", r).lower()
                            for r in (ti.get("TranscodeReasons") or [])[:2])
    elif ti:
        method, detail, reasons = "remux", "video untouched, audio or container converted", ""
    else:
        method, detail, reasons = "direct", "", ""
    total, pos = item.get("RunTimeTicks") or 0, ps.get("PositionTicks") or 0
    return {
        "id": s.get("Id", ""),
        # Not every client can be driven: a DLNA renderer or an old app may not accept
        # remote control at all, and showing a message is its own capability.
        # SupportsMediaControl is the flag Jellyfin's own dashboard keys its pause/stop
        # buttons on. Seen live: the Android app's native player reports False here
        # (its controllable session is a second, non-playing one for the same device).
        "remote": bool(s.get("SupportsMediaControl")),
        "can_message": "DisplayMessage" in (s.get("SupportedCommands") or []),
        "title": title, "sub": sub,
        "user": s.get("UserName", "?"),
        "device": s.get("DeviceName") or s.get("Client", "?"),
        "home": _is_home(s.get("RemoteEndPoint")),
        "paused": bool(ps.get("IsPaused")),
        "method": method, "detail": detail, "reasons": reasons,
        "mbps": round(ti["Bitrate"] / 1e6, 1) if ti.get("Bitrate") else None,
        "pct": min(100, round(100 * pos / total)) if total else 0,
        "pos": _clock(pos), "total": _clock(total),
    }


def now_playing(base_url, api_key):
    """Every session currently playing something, as flat dicts ready for a template.
    Needs a real API key (JELLYFIN_API_KEY) -- /Sessions is not available to the
    credential-delegation login above. Raises on any request failure; the caller
    decides how to show that."""
    r = requests.get(
        f"{base_url}/Sessions", params={"ActiveWithinSeconds": 180},
        headers={"Authorization": f'MediaBrowser Token="{api_key}"'}, timeout=8,
    )
    r.raise_for_status()
    return [_stream(s) for s in r.json() if s.get("NowPlayingItem")]


PLAYSTATE_COMMANDS = ("Pause", "Unpause", "Stop")
SESSION_ID_RE = re.compile(r"[0-9a-fA-F]{16,64}")


def _post(base_url, api_key, path, **kwargs):
    r = requests.post(f"{base_url}{path}", headers={"Authorization": f'MediaBrowser Token="{api_key}"'},
                      timeout=8, **kwargs)
    r.raise_for_status()


def playstate(base_url, api_key, session_id, command):
    """Pause / Unpause / Stop someone's playback -- the same call Jellyfin's own
    dashboard makes. Both arguments are validated here because they go into the URL."""
    if command not in PLAYSTATE_COMMANDS or not SESSION_ID_RE.fullmatch(session_id):
        raise ValueError("bad session id or command")
    _post(base_url, api_key, f"/Sessions/{session_id}/Playing/{command}")


def send_message(base_url, api_key, session_id, text, header="Message from the server", timeout_ms=10000):
    """Pop a message on that client's screen (Jellyfin's "send message to device")."""
    if not SESSION_ID_RE.fullmatch(session_id):
        raise ValueError("bad session id")
    _post(base_url, api_key, f"/Sessions/{session_id}/Message",
          json={"Header": header, "Text": text, "TimeoutMs": timeout_ms})


def user_standing(base_url, api_key, user_id):
    """What Jellyfin says about this account right now: "admin", "user", or "gone"
    (deleted or disabled). Raises on a request failure -- the caller decides what an
    unreachable Jellyfin means."""
    r = requests.get(f"{base_url}/Users/{user_id}",
                     headers={"Authorization": f'MediaBrowser Token="{api_key}"'}, timeout=8)
    if r.status_code in (400, 404):
        return "gone"
    r.raise_for_status()
    policy = r.json().get("Policy") or {}
    if policy.get("IsDisabled"):
        return "gone"
    return "admin" if policy.get("IsAdministrator") else "user"
