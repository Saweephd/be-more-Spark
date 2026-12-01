"""BMO away from home: the campus Wi-Fi (eduroam) and the tunnel back to the home network.

Away from home BMO can hear and speak by itself, but its thinking (the language model) and its fast
speech to text live on two computers at home. So, when BMO is on eduroam or the phone hotspot, it brings
up a Virtual Private Network (VPN) tunnel to the home OpenVPN server and reaches them as if it were home.

  eduroam   saved once as the NetworkManager connection "bmo-eduroam" (ops/bmo_wifi.py eduroam).
            Settings are Carnegie Mellon's published ones: WPA2 Enterprise, Protected EAP (PEAP),
            inner method MSCHAPv2, and the sign-in server must prove it is wireless.cmu.edu.
  tunnel    saved once as "bmo-home-vpn" from an OpenVPN profile (ops/bmo_wifi.py vpn FILE). Only traffic
            for the home network goes through it; everything else uses the Wi-Fi BMO is on.
  tend()    called every 20 seconds by the agent: away means tunnel up, home means tunnel down.

Passwords never appear on a command line: they are fed to NetworkManager's editor on its input.
"""
import os
import re
import socket
import subprocess
import time

from core import wifi
from core.wifi import _run, _split

EDUROAM = wifi.EDUROAM
VPN = "bmo-home-vpn"
EDUROAM_SERVER = "wireless.cmu.edu"      # the name on Carnegie Mellon's sign-in server certificate
AWAY = (wifi.HOTSPOT, EDUROAM)
PLACEHOLDER = "YOUR_SERVER_IP"           # what a Synology export leaves where the home address goes
SECRET = os.path.expanduser("~/.config/bmo/home-vpn.secret")   # only BMO's own account can read it
RETRY_S = (60, 300, 900)                # after a failed try wait 1, then 5, then 15 minutes: a wrong
_last_try = [0.0]                       # password must not hammer the home server and trip its alarms
_fails = [0, 0.0]                       # failed tries in a row, and the password file's date when they began


def _edit(name, settings, timeout=30):
    """Set private values on a saved connection through `nmcli connection edit`, which reads them from
    its input, so they never show in the list of running programs. Returns True when it saved."""
    lines = ["nmcli save-confirmation no"] + ["set %s %s" % kv for kv in settings] + ["save persistent", "quit"]
    try:
        r = subprocess.run(["nmcli", "connection", "edit", name], input="\n".join(lines) + "\n",
                           capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return False
    return r.returncode == 0


def _secret(name, field, run=_run):
    return run(["-s", "-g", field, "con", "show", name])[1]


def names(run=_run):
    """Every saved connection name, whatever its kind."""
    _, out, _ = run(["-t", "-f", "NAME,TYPE", "con", "show"])
    return [f[0] for f in map(_split, out.splitlines()) if f and f[0]]


def save_eduroam(identity, password, run=_run, edit=_edit):
    """Remember eduroam. It joins by itself when in range and the home Wi-Fi is not."""
    if not re.match(r"^[^@\s]+@[^@\s]+\.[^@\s]+$", identity or ""):
        return False, "the username must look like name@andrew.cmu.edu"
    if not password:
        return False, "no password given"
    run(["con", "delete", EDUROAM])
    code, _, err = run(["con", "add", "type", "wifi", "ifname", wifi.IFACE, "con-name", EDUROAM, "ssid", "eduroam",
                        "connection.autoconnect", "yes", "connection.autoconnect-priority", "-5",
                        "wifi-sec.key-mgmt", "wpa-eap", "802-1x.eap", "peap", "802-1x.phase2-auth", "mschapv2",
                        "802-1x.identity", identity, "802-1x.system-ca-certs", "yes",
                        "802-1x.domain-suffix-match", EDUROAM_SERVER, "802-1x.password-flags", "0"])
    if code != 0:
        return False, err or "NetworkManager refused the connection"
    if not edit(EDUROAM, [("802-1x.password", password)]) or _secret(EDUROAM, "802-1x.password", run) != password:
        run(["con", "delete", EDUROAM])
        return False, "the password could not be stored"
    return True, ""


def set_eduroam_password(password, run=_run, edit=_edit):
    if EDUROAM not in names(run):
        return False, "eduroam is not set up yet"
    if not password:
        return False, "no password given"
    if not edit(EDUROAM, [("802-1x.password", password)]) or _secret(EDUROAM, "802-1x.password", run) != password:
        return False, "the password could not be stored"
    return True, ""


def eduroam_identity(run=_run):
    if EDUROAM not in names(run):
        return None
    return run(["-g", "802-1x.identity", "con", "show", EDUROAM])[1] or None


def profile_needs_address(path):
    try:
        return PLACEHOLDER in open(path, errors="replace").read()
    except OSError:
        return False


def save_vpn(path, username, password, address=None, run=_run, keep=None):
    """Remember the home tunnel from an OpenVPN profile file. Returns (worked, why not)."""
    keep = keep or _keep
    if not os.path.isfile(path):
        return False, "there is no file at %s" % path
    if not password or "\n" in password:
        return False, "no password given"
    use = path
    if address:
        if not re.match(r"^[A-Za-z0-9.-]+$", address):
            return False, "the home address may only have letters, digits, dots and dashes"
        folder = os.path.expanduser("~/.config/bmo")
        os.makedirs(folder, mode=0o700, exist_ok=True)
        use = os.path.join(folder, "bmo-home-vpn.ovpn")
        fd = os.open(use, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(open(path, errors="replace").read().replace(PLACEHOLDER, address))
    run(["con", "delete", VPN])
    code, out, err = run(["con", "import", "type", "openvpn", "file", use])
    if code != 0:
        if "plugin" in (err + out).lower():
            return False, "the OpenVPN add-on is not installed (sudo apt install -y network-manager-openvpn)"
        return False, err or out or "NetworkManager could not read the profile"
    m = re.search(r"\(([0-9a-f-]{36})\)", out)
    if not m:
        return False, "the profile was read but NetworkManager did not say what it saved"
    uuid = m.group(1)
    code, _, err = run(["con", "modify", uuid, "connection.id", VPN, "connection.autoconnect", "no",
                        "ipv4.never-default", "yes", "ipv6.method", "disabled",
                        "+vpn.data", "username=%s" % username, "+vpn.data", "password-flags=2"])
    if code != 0:
        run(["con", "delete", uuid])
        return False, err or "the tunnel could not be set up"
    try:
        keep(password)
    except OSError as e:
        run(["con", "delete", VPN])
        return False, "the tunnel password could not be stored (%s)" % e
    return True, ""


def _keep(password, path=None):
    """The tunnel password goes in a file only BMO's account can read, in the form NetworkManager takes
    when a connection is raised. NetworkManager's editor does not keep tunnel passwords, so it lives here."""
    path = path or SECRET
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write("vpn.secrets.password:%s\n" % password)


def active(run=_run):
    """Names of the connections that are up now."""
    _, out, _ = run(["-t", "-f", "NAME,TYPE", "con", "show", "--active"])
    return [f[0] for f in map(_split, out.splitlines()) if f and f[0]]


def where(run=_run):
    """'away' on eduroam or the phone, 'home' on any other Wi-Fi, None with no Wi-Fi at all."""
    name, _ = wifi.current(run)
    if not name:
        return None
    return "away" if name in AWAY else "home"


def tunnel(up, run=_run):
    if up:
        extra = ["passwd-file", SECRET] if os.path.isfile(SECRET) else []
        return run(["-w", "40", "con", "up", VPN] + extra, 55)[0] == 0
    return run(["-w", "15", "con", "down", VPN], 25)[0] == 0


def test_login(run=_run):
    """Does the home server accept the saved name and password? Tried once, with the tunnel's routes
    left out so nothing on the home network is disturbed while BMO is at home."""
    run(["con", "modify", VPN, "ipv4.ignore-auto-routes", "yes"])
    try:
        ok = tunnel(True, run)
        tunnel(False, run)
    finally:
        run(["con", "modify", VPN, "ipv4.ignore-auto-routes", "no"])
    return ok


def tend(run=_run, now=time.time):
    """Keep the tunnel matched to where BMO is. Returns 'up', 'down', 'failed', or None for nothing to do."""
    if VPN not in names(run):
        return None
    place, is_up = where(run), VPN in active(run)
    if place == "away" and not is_up:
        stamp = os.path.getmtime(SECRET) if os.path.isfile(SECRET) else 0.0
        if stamp != _fails[1]:                       # the password was typed again: start afresh
            _fails[0], _fails[1], _last_try[0] = 0, stamp, 0.0
        if now() - _last_try[0] < RETRY_S[min(_fails[0], len(RETRY_S)) - 1 if _fails[0] else 0] and _last_try[0]:
            return None
        _last_try[0] = now()
        if tunnel(True, run):
            _fails[0] = 0
            return "up"
        _fails[0] += 1
        return "failed"
    if place == "home" and is_up:
        return "down" if tunnel(False, run) else "failed"
    return None


def home_services():
    """(label, host, port) of the two home computers BMO needs for a full conversation."""
    from core import config
    m = re.match(r"^\w+://([^:/]+):(\d+)", config.LLM_URL)
    out = [("thinking", m.group(1), int(m.group(2)))] if m else []
    host, _, port = str(config.STT_REMOTE).partition(":")
    if host and port.isdigit():
        out.append(("hearing", host, int(port)))
    return out


def reach(host, port, timeout=4):
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def check_home(reach=reach):
    """[(label, reachable)] for the home computers."""
    return [(label, reach(host, port)) for label, host, port in home_services()]


def status_lines(run=_run):
    saved = names(run)
    ident = eduroam_identity(run)
    lines = ["eduroam: " + ("saved for %s" % ident if ident else "not set up (run: ops/bmo-ctl.sh wifi eduroam)")]
    if VPN in saved:
        lines.append("Home tunnel: saved, " + ("up" if VPN in active(run) else "down"))
    else:
        lines.append("Home tunnel: not set up (run: ops/bmo-ctl.sh wifi vpn FILE.ovpn)")
    return lines
