"""BMO and the phone hotspot, for bmo-ctl.sh.

  status      Which Wi-Fi BMO is on, and whether a hotspot is saved
  setup       Save the phone hotspot: pick it from the networks in range, then type its password
              (the password is typed here, hidden, and goes straight to NetworkManager)
  hotspot     Move to the phone hotspot now
  home        Move back to the home Wi-Fi
  forget      Remove the saved hotspot

Away from home (the campus Wi-Fi and the tunnel back to the home network):
  eduroam NAME@andrew.cmu.edu   Save eduroam; asks for the password, hidden. Run it again to change the password.
  vpn FILE.ovpn                 Save the home tunnel from an OpenVPN profile; asks for its username and password
  vpn-up | vpn-down             Bring the tunnel up or down by hand (BMO does this by itself every 20 seconds)
  check                         Can BMO reach the two home computers it needs right now?
  rehearse                      Dress rehearsal: hop to the phone hotspot, raise the tunnel, check home, say the
                                result out loud, hop back. The result is also in ~/bmo-away-test.log
  forget-eduroam | forget-vpn   Remove them

By voice: "BMO, switch to my phone hotspot" and "BMO, go back to the home Wi-Fi".
"""
import getpass
import json
import os
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core import away, wifi  # noqa: E402


def in_session(argv, payload=None):
    """A remote login may not change the network, BMO's own session may. Run this script again inside it.
    Anything private goes down a pipe, never on a command line."""
    cmd = ["systemd-run", "--user", "--quiet", "--wait", "--pipe", "--collect", sys.executable, os.path.abspath(__file__)] + argv
    r = subprocess.run(cmd, input=json.dumps(payload) if payload is not None else None, text=True)
    return r.returncode


def main(argv):
    cmd = argv[0] if argv else "status"
    if cmd == "status":
        print(wifi.status_line())
        ssid = wifi.hotspot_name()
        print("Saved phone hotspot: %s" % (ssid or "none yet (run: ops/bmo-ctl.sh wifi setup)"))
        for line in away.status_lines():
            print(line)
        return 0
    if cmd == "eduroam":
        ident = argv[1] if len(argv) > 1 else away.eduroam_identity()
        if not ident:
            print("Give the username: ops/bmo-ctl.sh wifi eduroam NAME@andrew.cmu.edu")
            return 2
        password = _ask("Password for %s (hidden as you type): " % ident)
        if password is None:
            return 2
        return _hand(["_eduroam"], {"identity": ident, "password": password})
    if cmd == "_eduroam":
        p = json.loads(sys.stdin.read())
        ok, err = away.save_eduroam(p["identity"], p["password"])
        print("Saved. BMO joins eduroam by itself when it is in range and the home Wi-Fi is not."
              if ok else "Could not save eduroam: %s" % err)
        return 0 if ok else 1
    if cmd == "vpn":
        if len(argv) < 2 or not os.path.isfile(os.path.expanduser(argv[1])):
            print("Give the OpenVPN profile file: ops/bmo-ctl.sh wifi vpn ~/home.ovpn")
            return 2
        path = os.path.abspath(os.path.expanduser(argv[1]))
        address = None
        try:
            if away.profile_needs_address(path):
                address = input("This profile has no home address in it yet. Home's public name or address: ").strip()
            user = input("Tunnel username: ").strip()
        except (KeyboardInterrupt, EOFError):
            print("\nNothing changed.")
            return 2
        password = _ask("Tunnel password for %s (hidden as you type): " % user)
        if password is None or not user:
            return 2
        return _hand(["_vpn"], {"path": path, "username": user, "password": password, "address": address})
    if cmd == "_vpn":
        p = json.loads(sys.stdin.read())
        ok, err = away.save_vpn(p["path"], p["username"], p["password"], p.get("address"))
        if not ok:
            print("Could not save the tunnel: %s" % err)
            return 1
        print("Saved. Checking the name and password with the home server (up to a minute)...")
        if away.test_login():
            print("The home server accepted them. BMO raises the tunnel by itself on eduroam or the phone hotspot.")
            return 0
        print("The home server did NOT accept that name and password (or could not be reached).")
        print("Run this again with the right ones. BMO will not keep trying a wrong password.")
        return 1
    if cmd in ("vpn-up", "vpn-down", "forget-eduroam", "forget-vpn", "_rehearse") and not wifi.allowed():
        return in_session([cmd])
    if cmd in ("vpn-up", "vpn-down"):
        ok = away.tunnel(cmd == "vpn-up")
        print(("Tunnel is %s." % ("up" if cmd == "vpn-up" else "down")) if ok else "That did not work.")
        return 0 if ok else 1
    if cmd in ("forget-eduroam", "forget-vpn"):
        code = wifi._run(["con", "delete", away.EDUROAM if cmd == "forget-eduroam" else away.VPN])[0]
        print("Forgotten." if code == 0 else "There was nothing saved.")
        return 0
    if cmd == "check":
        return 0 if _check() else 1
    if cmd == "rehearse":
        if not wifi.hotspot_name() or away.VPN not in away.names():
            print("The rehearsal needs both the phone hotspot and the home tunnel saved first.")
            return 2
        subprocess.run(["systemd-run", "--user", "--quiet", "--collect", "--unit", "bmo-rehearse", sys.executable,
                        os.path.abspath(__file__), "_rehearse"])
        print("Started. Turn on the phone hotspot now. BMO will say how it went in a minute or two,")
        print("then come back to the home Wi-Fi. If you are logged in over Wi-Fi, this window will freeze for a while.")
        return 0
    if cmd == "_rehearse":
        return _rehearse()
    if cmd == "_scan":
        print(json.dumps(wifi.scan(passes=3)))
        return 0
    if cmd == "setup":
        print("Looking for networks (about 15 seconds). Keep the phone's hotspot page open...")
        if wifi.allowed():
            seen = wifi.scan(passes=3)
        else:                                       # a remote login cannot ask for a fresh scan; BMO's own session can
            r = subprocess.run(["systemd-run", "--user", "--quiet", "--wait", "--pipe", "--collect", sys.executable,
                                os.path.abspath(__file__), "_scan"], capture_output=True, text=True)
            try:
                seen = json.loads(r.stdout.strip().splitlines()[-1])
            except (ValueError, IndexError):
                seen = wifi.scan()
        if not seen:
            print("No Wi-Fi networks in range.")
        for i, s in enumerate(seen, 1):
            print("  %2d. %s" % (i, s))
        try:
            pick = input("Type the number of your phone above (or its name): ").strip()
        except (KeyboardInterrupt, EOFError):
            print("\nNothing changed.")
            return 2
        if pick.isdigit() and 0 < int(pick) <= len(seen):
            ssid = seen[int(pick) - 1]
        else:
            ssid = wifi.closest(pick, seen) if pick else None
            if pick and not ssid:
                print("\"%s\" is not in range right now, so BMO cannot check the name. Nothing changed." % pick)
                print("Open the hotspot page on the phone and run this again, then pick it by number.")
                return 2
            if ssid and ssid != pick:
                print("Using the name exactly as the phone sends it: %s" % ssid)
        if not ssid:
            print("Nothing chosen.")
            return 2
        try:
            password = getpass.getpass("Password for \"%s\" (hidden as you type): " % ssid)
        except (KeyboardInterrupt, EOFError):
            print("\nNothing changed.")
            return 2
        payload = {"ssid": ssid, "password": password}
        if wifi.allowed():
            return _save(payload)
        return in_session(["_save"], payload)
    if cmd == "_save":
        return _save(json.loads(sys.stdin.read()))
    if cmd in ("hotspot", "home", "forget") and not wifi.allowed():
        return in_session([cmd])
    if cmd in ("hotspot", "home"):
        ok, line = wifi.switch(cmd)
        print(line)
        return 0 if ok else 1
    if cmd == "forget":
        print("Forgotten." if wifi.forget() else "There was no saved hotspot.")
        return 0
    print(__doc__)
    return 2


def _ask(prompt):
    try:
        return getpass.getpass(prompt)
    except (KeyboardInterrupt, EOFError):
        print("\nNothing changed.")
        return None


def _hand(argv, payload):
    """Run a private step where it is allowed to change the network, with its secrets on a pipe."""
    if wifi.allowed():
        return subprocess.run([sys.executable, os.path.abspath(__file__)] + argv, input=json.dumps(payload), text=True).returncode
    return in_session(argv, payload)


def _check(say=print):
    results = away.check_home()
    for label, ok in results:
        say("  %-9s %s" % (label, "reachable" if ok else "NOT reachable"))
    return bool(results) and all(ok for _, ok in results)


def _rehearse():
    import time
    log = open(os.path.expanduser("~/bmo-away-test.log"), "a", buffering=1)

    def note(text):
        log.write("%s %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), text))

    note("---- rehearsal ----")
    ok, line = wifi.switch("hotspot", tries=8)
    note("hotspot: %s" % line)
    verdict = line
    if ok:
        up = away.VPN in away.active() or away.tunnel(True)
        note("tunnel: %s" % ("up" if up else "FAILED"))
        good = up and _check(note)
        verdict = ("BMO reached home through the tunnel. BMO is ready for campus." if good else
                   "The tunnel came up, but BMO could not reach home." if up else "BMO could not raise the tunnel home.")
        note(verdict)
        away.tunnel(False)
        note("home: %s" % wifi.switch("home")[1])
    try:
        from core.tts import play_audio_on_hardware
        play_audio_on_hardware(verdict)
    except Exception as e:
        note("could not speak: %s" % e)
    return 0


def _save(payload):
    ok, err = wifi.save(payload["ssid"], payload.get("password", ""))
    if ok:
        print("Saved. BMO will join \"%s\" by itself when the home Wi-Fi is out of range," % payload["ssid"])
        print("or when you say: BMO, switch to my phone hotspot.")
        return 0
    print("Could not save it: %s" % err)
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
