"""Simulated-flight tests for monitor.py. Run: python3 monitor/test_monitor.py"""
import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import monitor as M  # noqa: E402

MIN = 60_000


class Sim:
    def __init__(self):
        self.t = 1_766_000_000_000
        self.air = {}          # tail -> aircraft dict, or None
        self.down = False
        self.sent = []
        self.ctl = []

    def clock(self):
        return self.t

    def fetch(self, tail):
        if self.down:
            return False, None
        a = self.air.get(tail)
        return True, (dict(r=tail, hex="abc123", t="C182", seen=1, **a) if a else None)

    def read_ctl(self, since):
        out, self.ctl = self.ctl, []
        return out

    def send(self, subject, body, urgent):
        self.sent.append(subject)

    def mon(self, state):
        return M.Monitor(state, fetch=self.fetch, ctl=self.read_ctl, send=self.send, clock=self.clock)


FLY = dict(alt_baro=4500, gs=115, lat=35.2, lon=-80.9, squawk="1200")
GND = dict(alt_baro="ground", gs=5, lat=35.2, lon=-80.9, squawk="1200")


class T(unittest.TestCase):
    def setUp(self):
        self.sim, self.state = Sim(), {}
        self.m = self.sim.mon(self.state)

    def run_min(self, n):
        for _ in range(n):
            self.m.step()
            self.sim.t += MIN

    def test_takeoff_land(self):
        self.sim.air["N389CP"] = GND
        self.run_min(1)
        self.sim.air["N389CP"] = FLY
        self.run_min(1)
        self.sim.air["N389CP"] = GND
        self.run_min(1)
        self.assertEqual(self.sim.sent, ["N389CP is airborne", "N389CP landed"])

    def test_first_run_is_silent(self):
        self.sim.air["N389CP"] = FLY
        self.run_min(1)
        self.assertEqual(self.sim.sent, [])

    def test_lost_then_ack(self):
        self.sim.air["N389CP"] = GND
        self.run_min(1)
        self.sim.air["N389CP"] = FLY
        self.run_min(1)
        self.sim.air["N389CP"] = None
        self.run_min(9)
        self.assertEqual(self.sim.sent, ["N389CP is airborne"])
        self.run_min(2)
        self.assertIn("URGENT: N389CP signal lost", self.sim.sent)
        self.sim.ctl.append({"event": "message", "id": "x1", "message": json.dumps({"t": "ack", "tail": "N389CP"})})
        self.run_min(1)
        self.assertEqual(self.state["tails"]["N389CP"]["status"], "off")
        self.assertEqual(self.state["ctl_since"], "x1")

    # Lakefront (KNEW) is at 30.0424, -90.0283, elevation 8 ft.
    def lose_signal(self, minutes=12, **last):
        self.sim.air["N389CP"] = GND
        self.run_min(1)
        self.sim.air["N389CP"] = dict(FLY, baro_rate=0)
        self.run_min(1)
        self.sim.air["N389CP"] = dict(dict(FLY, lat=30.037, lon=-90.030, alt_baro=300, gs=60, baro_rate=-500), **last)
        self.run_min(1)
        self.sim.air["N389CP"] = None
        self.sim.sent.clear()
        self.run_min(minutes)
        return self.sim.sent

    PROBABLE = "N389CP probably landed at KNEW (not confirmed)"
    LOST = "URGENT: N389CP signal lost"

    def test_signal_drop_on_final_is_probable_landing(self):
        self.assertEqual(self.lose_signal(), [self.PROBABLE])

    def test_waits(self):
        self.assertEqual(self.lose_signal(minutes=4), [self.PROBABLE])
        self.setUp()
        self.assertEqual(self.lose_signal(minutes=9, alt_baro=3000), [])
        self.run_min(3)
        self.assertEqual(self.sim.sent, [self.LOST])

    def test_dropout_under_ten_minutes_is_silent(self):
        self.lose_signal(minutes=8, alt_baro=3000)
        self.sim.air["N389CP"] = FLY
        self.run_min(5)
        self.assertEqual(self.sim.sent, [])

    def test_real_losses_stay_urgent(self):
        for name, last in {
            "climbing out": dict(baro_rate=600),
            "level": dict(baro_rate=0),
            "too high": dict(alt_baro=1500),
            "far from any airport": dict(lat=30.15, lon=-90.2),
            "no vertical speed": dict(baro_rate=None),
            "no altitude": dict(alt_baro=None),
        }.items():
            with self.subTest(name):
                self.setUp()
                self.assertEqual(self.lose_signal(**last), [self.LOST])

    def test_old_fix_is_not_trusted(self):
        self.lose_signal()
        self.setUp()
        self.sim.air["N389CP"] = dict(FLY, lat=30.037, lon=-90.030, alt_baro=300, baro_rate=-500)
        self.run_min(1)
        self.sim.air["N389CP"] = dict(gs=90)  # still heard, but no position
        self.run_min(4)
        self.sim.air["N389CP"] = None
        self.run_min(12)
        self.assertEqual(self.sim.sent, [self.LOST])

    def test_no_airport_list_stays_urgent(self):
        saved, M.AIRPORTS = M.AIRPORTS, []
        try:
            self.assertEqual(self.lose_signal(), [self.LOST])
        finally:
            M.AIRPORTS = saved

    def test_after_probable_landing(self):
        self.lose_signal()
        self.sim.air["N389CP"] = {}  # signal with no data says nothing
        self.run_min(1)
        self.sim.air["N389CP"] = None
        self.run_min(5)
        self.assertEqual(self.sim.sent, [self.PROBABLE])
        self.sim.air["N389CP"] = GND
        self.run_min(1)
        self.sim.air["N389CP"] = FLY
        self.run_min(1)
        self.assertEqual(self.sim.sent[1:], ["N389CP landing confirmed", "N389CP is airborne"])

    def test_probable_landing_ack_and_overdue(self):
        self.lose_signal()
        self.state["returns"]["N389CP"] = self.sim.t + 5 * MIN
        self.run_min(60)
        self.assertEqual(self.sim.sent[1:], ["URGENT: N389CP landing not confirmed, return time has passed"])
        self.sim.ctl.append({"event": "message", "id": "x2", "message": json.dumps({"t": "ack", "tail": "N389CP"})})
        self.run_min(1)
        self.assertEqual(self.state["tails"]["N389CP"]["status"], "off")

    def test_blank_signal_while_lost_stays_lost(self):
        self.lose_signal(alt_baro=3000)
        self.sim.air["N389CP"] = {}
        self.run_min(1)
        self.sim.air["N389CP"] = None
        self.run_min(5)
        self.assertEqual(self.state["tails"]["N389CP"]["status"], "lost")
        self.assertEqual(self.sim.sent, [self.LOST])

    def test_overdue_repeats_then_stops(self):
        self.sim.air["N389CP"] = GND
        self.run_min(1)
        self.sim.ctl.append({"event": "message", "id": "r1",
                             "message": json.dumps({"t": "ret", "tail": "N389CP", "at": self.sim.t + 10 * MIN})})
        self.sim.air["N389CP"] = FLY
        self.run_min(120)
        n = self.sim.sent.count("URGENT: N389CP is overdue")
        self.assertEqual(n, 5)  # first alert + 4 repeats every 15 min

    def test_clearing_return_stops_overdue(self):
        self.sim.air["N389CP"] = FLY
        self.state["returns"]["N389CP"] = self.sim.t - MIN
        self.run_min(1)
        self.sim.ctl.append({"event": "message", "id": "r2", "message": json.dumps({"t": "ret", "tail": "N389CP", "at": None})})
        self.run_min(60)
        self.assertEqual(self.sim.sent.count("URGENT: N389CP is overdue"), 1)

    def test_emergency_squawk_once(self):
        self.sim.air["N780CP"] = dict(FLY, squawk="7700")
        self.run_min(5)
        self.assertEqual(self.sim.sent, ["URGENT: N780CP squawking 7700 (emergency)"])

    def test_feed_down_alert(self):
        self.sim.air["N389CP"] = GND
        self.run_min(1)
        self.sim.air["N389CP"] = FLY
        self.run_min(1)
        self.sim.down = True
        self.run_min(20)
        self.assertIn("URGENT: Flight monitor can't reach ADS-B data", self.sim.sent)
        self.sim.down = False
        self.run_min(1)
        self.assertIn("Flight monitor: ADS-B data is back", self.sim.sent)

    def test_ignores_unknown_tail_in_control(self):
        self.sim.ctl.append({"event": "message", "id": "z", "message": json.dumps({"t": "ret", "tail": "N12345", "at": 1})})
        self.run_min(1)
        self.assertEqual(self.state["returns"], {})


if __name__ == "__main__":
    unittest.main(verbosity=1)
