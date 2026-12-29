"""Frames after the h1 swap take their Beacon from the h1 dictionary; older frames keep the fixed offsets."""
import datetime as dt
import importlib
import os
import struct
import unittest
from unittest import mock

import helpers  # noqa: F401  (puts tinygs_tle on sys.path)

eo = importlib.import_module("electra_ops")  # after helpers, so running this file alone works

# Channel values of a real h1 Beacon from TinyGS (2026-12-23 15:25:36Z, BootCount 39, NORMAL, solar).
H1_VALUES = {
    "ReferenceDeployment.startupManager.BootCount": 39,
    "ReferenceDeployment.modeManager.CurrentMode": 2,  # a U8 in the h1 dictionary
    "ReferenceDeployment.detumbleManager.AngularVelocityMagnitude": 0.0,
    "ReferenceDeployment.ina219SysManager.Voltage": 10.503999,
    "ReferenceDeployment.ina219SysManager.Power": 0.0,
    "ReferenceDeployment.ina219SolManager.Power": 0.7808,
    "ReferenceDeployment.powerMonitor.TotalPowerConsumption": 69833.97,
    "ReferenceDeployment.powerMonitor.TotalPowerGenerated": 42905.83,
    "ComCcsdsLora.tcSecurityDeframer.CurrentSequenceNumber": 47403,
    "ComCcsdsUart.tcSecurityDeframer.CurrentSequenceNumber": 47210,
    "ReferenceDeployment.lora.BytesReceived": 2415,
}


def frame(pid, ch_len, secs=1798039147):
    """Minimal TM frame with one apid-4 packet: descriptor 4, packet id, F Prime time, ch_len channel bytes."""
    pay = struct.pack(">HH", 4, pid) + struct.pack(">HBII", 3, 0, secs, 0) + bytes(ch_len)
    sp = struct.pack(">HHH", 0x0004, 0xC000, len(pay) - 1) + pay
    body = struct.pack(">HBB", 0x0032, 1, 1) + b"\0\0" + sp
    body += eo.crc16(body).to_bytes(2, "big")
    return b"\0\0\0\0" + body


class FakeDict:
    def telemetry(self, pay):
        return struct.unpack_from(">I", pay, 7)[0], 1, "Beacon", H1_VALUES


AFTER = eo.H1_SWAP + dt.timedelta(days=2)
BEFORE = eo.H1_SWAP - dt.timedelta(days=2)


class H1Beacon(unittest.TestCase):
    def test_unexpected_h1_layout_warns_instead_of_raising(self):
        class Odd:
            def telemetry(self, pay):
                return 0, 1, "Beacon", {"ReferenceDeployment.startupManager.BootCount": 40}

        with mock.patch.object(eo, "fprime", return_value=(None, Odd())):
            self.assertIsNone(eo.decode(frame(1, 65), AFTER)["beacon"])

    def test_h1_frame_uses_h1_dictionary(self):
        with mock.patch.object(eo, "fprime", return_value=(None, FakeDict())) as fp:
            d = eo.decode(frame(1, 65), AFTER)
        fp.assert_called_with(eo.H1_SWAP)
        self.assertEqual(d["kinds"], ["Beacon"])
        self.assertEqual(d["sc_time"], 1798039147)
        self.assertEqual(d["beacon"], {"BootCount": 39, "CurrentMode": 2, "AngularVelocityMagnitude": 0.0,
                                       "Voltage": 10.504, "SysPower": 0.0, "SolPower": 0.7808,
                                       "CurrentSequenceNumber": 47403, "BytesReceived": 2415})

    def test_h1_frame_without_dictionary_is_tagged_but_undecoded(self):
        with mock.patch.object(eo, "fprime", return_value=(None, None)):
            d = eo.decode(frame(1, 65), AFTER)
        self.assertEqual((d["kinds"], d["beacon"]), (["Beacon"], None))

    def test_old_frame_keeps_fixed_offsets(self):
        with mock.patch.object(eo, "fprime", side_effect=AssertionError("old Beacons need no dictionary")):
            d = eo.decode(frame(1, 81), BEFORE)
        self.assertEqual(d["beacon"]["BootCount"], 0)
        self.assertIn("AngularVelocity", d["beacon"])

    def test_old_short_beacon_is_not_a_beacon(self):
        self.assertEqual(eo.decode(frame(1, 65), BEFORE)["kinds"], ["tlm1"])

    def test_boot_base_moves_with_each_image(self):
        v202 = eo.V202_BOOT + dt.timedelta(hours=1)
        self.assertEqual((eo.boot_base(BEFORE), eo.boot_base(AFTER), eo.boot_base(v202)), (38, 39, 1))



class KnownAlerts(unittest.TestCase):
    def status(self, *beacons, events=(), sc=None, extra=()):
        """STATUS.md for Beacons (id, t, BootCount, mode, V); sc overrides their spacecraft times."""
        import tempfile

        frames = [{"id": fid, "t": t, "sc_time": None, "crc_ok": True, "fc": 0, "kinds": ["event"],
                   "n_stations": 1, "raw": "", "beacon": None} for fid, t in events] + list(extra)
        for k, (fid, t, boot, mode, v) in enumerate(beacons):
            frames.append({"id": fid, "t": t, "sc_time": sc[k] if sc else int(t.timestamp()), "crc_ok": True,
                           "fc": k, "kinds": ["Beacon"], "n_stations": 1, "raw": "",
                           "beacon": {"BootCount": boot, "CurrentMode": mode, "Voltage": v, "SysPower": 0.0,
                                      "SolPower": 0.0, "CurrentSequenceNumber": 1, "BytesReceived": 0}})
        with tempfile.TemporaryDirectory() as d, mock.patch.object(eo, "OPS", d), \
                mock.patch.object(eo, "now", return_value=eo.V202_BOOT + dt.timedelta(hours=2)):
            os.makedirs(f"{d}/ops/scraper")
            frames.sort(key=lambda f: f["t"])
            eo.write_status({}, frames)
            return open(f"{d}/ops/scraper/STATUS.md").read()

    def head(self, *beacons, evt="", **kw):
        with mock.patch.object(eo, "contents", return_value=evt):
            return self.status(*beacons, **kw).split("# TinyGS scraper status")[0]

    def test_v202_boot_beacon_is_known_and_later_resets_alert(self):
        boot = eo.V202_BOOT + dt.timedelta(seconds=84)
        known_id = next(iter(eo.KNOWN_ALERTS))
        quiet = self.status((known_id, boot, 1, 0, 0.0), ("ok", boot + dt.timedelta(minutes=5), 1, 2, 10.5))
        head = quiet.split("# TinyGS scraper status")[0]
        self.assertNotIn("# ALERT", head)
        self.assertIn("Known, expected", head)
        for again in (2, 40):  # another v2.0.2 boot, or a fall-back to v2.0.1
            s = self.status((known_id, boot, 1, 0, 0.0), ("reset", boot + dt.timedelta(minutes=30), again, 2, 10.5))
            self.assertIn(f"BootCount {again} > 1", s.split("# TinyGS scraper status")[0])

    def test_startup_events_alert_outside_known_boots_even_at_bootcount_1(self):
        boot = eo.V202_BOOT + dt.timedelta(seconds=7)  # the 07:39:47Z version frame
        evt = "EVT version.FrameworkVersion(version=) | EVT version.LibraryVersions(version=)"

        def with_event(t):
            return self.head(("b1", t, 1, 2, 10.5), events=[("e1", t)], evt=evt)

        self.assertNotIn("# ALERT", with_event(boot))  # the known trial boot
        head = with_event(boot + dt.timedelta(minutes=40))  # a reset that still reads BootCount 1
        self.assertIn("# ALERT", head)
        self.assertIn("version.FrameworkVersion, version.LibraryVersions", head)

    def test_version_and_next_boot_replies_do_not_alert(self):
        t = eo.V202_BOOT + dt.timedelta(hours=1)
        evt = ("EVT version.ProjectVersion(version=) | EVT cmdDisp.OpCodeDispatched(Opcode=CdhCore.version.VERSION, "
               "port=4) | EVT updater.SetNextBoot(next=TEST)")
        self.assertNotIn("# ALERT", self.head(("b1", t, 1, 2, 10.5), events=[("e1", t)], evt=evt))

    def test_beacon_that_does_not_decode_alerts(self):
        t = eo.V202_BOOT + dt.timedelta(hours=1)
        bad = {"id": "bad", "t": t, "sc_time": int(t.timestamp()), "crc_ok": True, "fc": 9, "kinds": ["Beacon"],
               "n_stations": 1, "raw": "", "beacon": None}
        self.assertNotIn("# ALERT", self.head(("ok", t, 1, 2, 10.5)))
        self.assertIn("Beacon did not decode", self.head(("ok", t, 1, 2, 10.5), extra=[bad]))
        bad_known = dict(bad, id=next(iter(eo.KNOWN_ALERTS)))
        self.assertIn("# ALERT", self.head(("ok", t, 1, 2, 10.5), extra=[bad_known]))

    def test_spacecraft_clock_going_backwards_alerts(self):
        t = eo.V202_BOOT + dt.timedelta(hours=1)
        pair = (("a", t, 1, 2, 10.5), ("b", t + dt.timedelta(minutes=30), 1, 2, 10.5))
        self.assertNotIn("# ALERT", self.head(*pair))
        head = self.head(*pair, sc=[int(t.timestamp()), 500])  # the clock restarted near zero
        self.assertIn("possible reset", head)
        late = (("a", t, 1, 2, 10.5), ("old", t + dt.timedelta(minutes=1), 1, 2, 10.5),
                ("c", t + dt.timedelta(minutes=2), 1, 2, 10.5))
        t0 = int(t.timestamp())
        self.assertNotIn("# ALERT", self.head(*late, sc=[t0, t0 - 3600, t0 + 120]))  # a late copy of an old Beacon
        self.assertIn("possible reset", self.head(*late, sc=[t0, 500, 620]))  # a restart the next Beacon confirms

    def test_undecodable_event_frame_alerts(self):
        t = eo.V202_BOOT + dt.timedelta(hours=1)
        with mock.patch.object(eo, "contents", return_value=""):
            head = self.status(("b1", t, 1, 2, 10.5), events=[("e1", t)]).split("# TinyGS scraper status")[0]
        self.assertIn("did not decode", head)

    def test_radio_bytes_sent_falling_alerts_in_packet_time_order(self):
        t = eo.V202_BOOT + dt.timedelta(hours=1)
        t0 = int(t.timestamp())

        def radio(fid, rx_min, pkt, n):
            return {"id": fid, "t": t + dt.timedelta(minutes=rx_min), "sc_time": None, "crc_ok": True, "fc": 0,
                    "kinds": ["tlm11", "tlm8"], "n_stations": 1, "raw": "", "beacon": None,
                    "bytes_sent": (t0 + pkt, n)}

        steady = [radio("a", 0, 0, 1000), radio("b", 2, 60, 2000), radio("late", 3, 30, 1500), radio("dup", 4, 60, 2000)]  # late, queued and repeated packets
        self.assertNotIn("# ALERT", self.head(extra=steady))
        head = self.head(extra=steady + [radio("reset", 5, 200, 248)])  # the counter restarts: a reboot
        self.assertIn("radio BytesSent fell from 2000 to 248", head)
        clock_reset = self.head(extra=steady + [radio("rtc0", 5, -t0 + 600, 248)])  # stamped 1970: clock restarted
        self.assertIn("far from its receipt: clock reset?", clock_reset)
        undecoded = dict(radio("bad", 6, 300, 0), bytes_sent=None)
        self.assertIn("Radio packet did not decode", self.head(extra=steady + [undecoded]))
        self.assertNotIn("BytesSent fell", clock_reset)

    def test_known_boot_counter_restart_is_not_an_alert_whenever_it_arrives(self):
        pre = eo.KNOWN_BOOTS_PKT[0][0] - dt.timedelta(minutes=2)
        post = dt.datetime(2026, 12, 25, 7, 39, 14, tzinfo=dt.timezone.utc)

        def radio(fid, pkt, rx, n):
            return {"id": fid, "t": rx, "sc_time": None, "crc_ok": True, "fc": 0, "kinds": ["tlm8"],
                    "n_stations": 1, "raw": "", "beacon": None, "bytes_sent": (int(pkt.timestamp()), n)}

        late = post + dt.timedelta(minutes=30)  # the first post-boot Radio packet reaches TinyGS late
        head = self.head(extra=[radio("pre", pre, pre + dt.timedelta(seconds=35), 4061992), radio("post", post, late, 248)])
        self.assertNotIn("# ALERT", head)


if __name__ == "__main__":
    unittest.main()
