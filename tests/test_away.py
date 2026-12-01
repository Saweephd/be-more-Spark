"""eduroam and the tunnel home, with a pretend NetworkManager."""
import os
import tempfile
import unittest

from core import away, wifi

UUID = "0a1b2c3d-1111-2222-3333-444455556666"


class FakeNM:
    def __init__(self, saved=("CrownCorbi",), active=("CrownCorbi",), plugin=True, up_ok=True):
        self.saved, self.up, self.plugin, self.up_ok = {n: {} for n in saved}, list(active), plugin, up_ok
        self.calls = []

    def edit(self, name, settings, timeout=30):
        for k, v in settings:
            self.saved[name][k] = v.split("=", 1)[1].replace("\\,", ",").replace("\\\\", "\\") if k == "vpn.secrets" else v
        return True

    def __call__(self, args, timeout=45):
        self.calls.append(list(args))
        if "--active" in args:
            return 0, "\n".join("%s:%s" % (n, "vpn" if n == away.VPN else "802-11-wireless") for n in self.up), ""
        if args[:3] == ["-t", "-f", "NAME,TYPE"]:
            return 0, "\n".join("%s:%s" % (n, "vpn" if n == away.VPN else "802-11-wireless") for n in self.saved), ""
        if args[0] == "-s":
            v = self.saved.get(args[-1], {}).get(args[2], "")
            return 0, ("password = " + v) if args[2] == "vpn.secrets" and v else v, ""
        if args[0] == "-g":
            return 0, self.saved.get(args[-1], {}).get(args[1], "eduroam" if args[-1] == away.EDUROAM else args[-1]), ""
        if "add" in args:
            name = args[args.index("con-name") + 1]
            self.saved[name] = {"802-1x.identity": args[args.index("802-1x.identity") + 1]}
            return 0, "", ""
        if "import" in args:
            if not self.plugin:
                return 1, "", "Error: failed to find VPN plugin for openvpn."
            self.saved[UUID] = {"file": open(args[-1]).read()}
            return 0, "Connection 'home' (%s) successfully added." % UUID, ""
        if "modify" in args and "connection.id" not in args:
            return 0, "", ""
        if "modify" in args:
            self.saved[args[args.index("connection.id") + 1]] = self.saved.pop(args[2])
            return 0, "", ""
        if "delete" in args:
            return (0, "", "") if self.saved.pop(args[-1], None) is not None else (10, "", "unknown")
        if "up" in args:
            if self.up_ok:
                self.up.append(args[-1])
            return (0 if self.up_ok else 4), "", ""
        if "down" in args:
            self.up.remove(args[-1])
            return 0, "", ""
        return 0, "", ""


class Eduroam(unittest.TestCase):
    def test_saved_with_campus_settings_and_no_password_on_the_command_line(self):
        nm = FakeNM()
        self.assertEqual(away.save_eduroam("pat@andrew.cmu.edu", "s3cret, word", run=nm, edit=nm.edit), (True, ""))
        add = next(c for c in nm.calls if "add" in c)
        for want in ("wpa-eap", "peap", "mschapv2", "pat@andrew.cmu.edu", away.EDUROAM_SERVER):
            self.assertIn(want, add)
        self.assertEqual(add[add.index("802-1x.system-ca-certs") + 1], "yes")
        self.assertFalse(any("s3cret" in part for c in nm.calls for part in c))
        self.assertEqual(away.eduroam_identity(run=nm), "pat@andrew.cmu.edu")

    def test_bad_username_and_empty_password(self):
        nm = FakeNM()
        self.assertFalse(away.save_eduroam("pat", "x", run=nm, edit=nm.edit)[0])
        self.assertFalse(away.save_eduroam("pat@andrew.cmu.edu", "", run=nm, edit=nm.edit)[0])
        self.assertEqual(nm.calls, [])

    def test_password_not_stored_removes_the_half_made_connection(self):
        nm = FakeNM()
        ok, why = away.save_eduroam("pat@andrew.cmu.edu", "pw", run=nm, edit=lambda *a, **k: False)
        self.assertFalse(ok)
        self.assertNotIn(away.EDUROAM, nm.saved)

    def test_change_password(self):
        nm = FakeNM()
        self.assertFalse(away.set_eduroam_password("new", run=nm, edit=nm.edit)[0])
        away.save_eduroam("pat@andrew.cmu.edu", "old", run=nm, edit=nm.edit)
        self.assertTrue(away.set_eduroam_password("new", run=nm, edit=nm.edit)[0])
        self.assertEqual(nm.saved[away.EDUROAM]["802-1x.password"], "new")

    def test_going_home_never_picks_eduroam(self):
        self.assertEqual(wifi.EDUROAM, away.EDUROAM)
        self.assertIn(away.EDUROAM, away.AWAY)


class Tunnel(unittest.TestCase):
    def profile(self, text):
        f = tempfile.NamedTemporaryFile("w", suffix=".ovpn", delete=False)
        f.write(text)
        f.close()
        self.addCleanup(os.unlink, f.name)
        return f.name

    def test_save_is_split_tunnel_and_keeps_the_password_off_the_command_line(self):
        nm, path = FakeNM(), self.profile("remote home.example.org 1194\n")
        kept = []
        self.assertEqual(away.save_vpn(path, "bmo", "p,w\\d", run=nm, keep=kept.append), (True, ""))
        mod = next(c for c in nm.calls if "modify" in c)
        self.assertEqual(mod[mod.index("ipv4.never-default") + 1], "yes")
        self.assertEqual(mod[mod.index("connection.autoconnect") + 1], "no")
        self.assertIn("username=bmo", mod)
        self.assertIn("password-flags=2", mod)
        self.assertFalse(any("p,w" in part for c in nm.calls for part in c))
        self.assertEqual(kept, ["p,w\\d"])

    def test_password_file_is_private_and_in_the_form_networkmanager_reads(self):
        folder = tempfile.mkdtemp()
        path = os.path.join(folder, "sub", "secret")
        away._keep("pa:ss word", path)
        self.assertEqual(open(path).read(), "vpn.secrets.password:pa:ss word\n")
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)

    def test_missing_add_on_says_how_to_install_it(self):
        ok, why = away.save_vpn(self.profile("remote x 1194\n"), "bmo", "pw", run=FakeNM(plugin=False))
        self.assertFalse(ok)
        self.assertIn("network-manager-openvpn", why)

    def test_missing_file_and_bad_address(self):
        self.assertFalse(away.save_vpn("/nonexistent.ovpn", "u", "p", run=FakeNM())[0])
        path = self.profile("remote %s 1194\n" % away.PLACEHOLDER)
        self.assertTrue(away.profile_needs_address(path))
        self.assertFalse(away.save_vpn(path, "u", "p", address="bad name;rm", run=FakeNM())[0])

    def test_tend_raises_the_tunnel_away_and_drops_it_at_home(self):
        nm = FakeNM(saved=("CrownCorbi", away.EDUROAM, away.VPN), active=(away.EDUROAM,))
        away._last_try[0], away._fails[0] = 0.0, 0
        self.assertEqual(away.tend(run=nm, now=lambda: 1000.0), "up")
        self.assertIsNone(away.tend(run=nm, now=lambda: 1001.0))
        nm.up = ["CrownCorbi", away.VPN]
        self.assertEqual(away.tend(run=nm, now=lambda: 1002.0), "down")
        self.assertIsNone(away.tend(run=nm, now=lambda: 1003.0))

    def test_tend_backs_off_after_failures_and_does_nothing_without_a_tunnel(self):
        nm = FakeNM(saved=("CrownCorbi", wifi.HOTSPOT, away.VPN), active=(wifi.HOTSPOT,), up_ok=False)
        away._last_try[0], away._fails[0] = 0.0, 0
        self.assertEqual(away.tend(run=nm, now=lambda: 500.0), "failed")
        self.assertIsNone(away.tend(run=nm, now=lambda: 520.0))
        self.assertEqual(away.tend(run=nm, now=lambda: 561.0), "failed")
        self.assertIsNone(away.tend(run=nm, now=lambda: 700.0))
        self.assertEqual(away.tend(run=nm, now=lambda: 862.0), "failed")
        self.assertIsNone(away.tend(run=nm, now=lambda: 1500.0))
        self.assertEqual(away.tend(run=nm, now=lambda: 1763.0), "failed")
        nm.up_ok = True
        self.assertEqual(away.tend(run=nm, now=lambda: 2700.0), "up")
        self.assertEqual(away._fails[0], 0)
        self.assertIsNone(away.tend(run=FakeNM(saved=("CrownCorbi", wifi.HOTSPOT), active=(wifi.HOTSPOT,)), now=lambda: 9e9))
        self.assertIsNone(away.tend(run=FakeNM(saved=("CrownCorbi", away.VPN), active=()), now=lambda: 9e9))

    def test_login_check_leaves_routes_out_and_puts_them_back(self):
        nm = FakeNM(saved=("CrownCorbi", away.VPN), active=("CrownCorbi",))
        self.assertTrue(away.test_login(run=nm))
        mods = [c for c in nm.calls if "ignore-auto-routes" in " ".join(c)]
        self.assertEqual([c[-1] for c in mods], ["yes", "no"])
        self.assertNotIn(away.VPN, nm.up)

    def test_home_services_come_from_the_configuration(self):
        got = away.check_home(reach=lambda host, port: port == 11434)
        self.assertEqual(dict(got).get("thinking"), True)
        self.assertEqual(dict(got).get("hearing"), False)


if __name__ == "__main__":
    unittest.main()
