import json
import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..', 'src'))
import main  # noqa: E402


class FakeBridge:
    def __init__(self):
        self.state = {}
        self.history = []

    def set_state(self, topic, payload):
        self.state[topic] = payload
        self.history.append((topic, payload))


class ParseReport(unittest.TestCase):
    def test_grams(self):
        self.assertEqual(main.parse_report(bytes([3, 4, 2, 0, 0x2C, 0x01])), (4, 2, 300.0))

    def test_ounces_with_exponent(self):
        # 40 lb 5.2 oz = 645.2 oz, raw 6452, exponent -1
        status, unit, grams = main.parse_report(bytes([3, 4, 11, 0xFF, 0x34, 0x19]))
        self.assertEqual((status, unit), (4, 11))
        self.assertAlmostEqual(grams, 18291.1, places=1)

    def test_kg(self):
        self.assertEqual(main.parse_report(bytes([3, 4, 3, 0xFE, 150, 0]))[2], 1500.0)

    def test_under_zero_is_negative(self):
        self.assertEqual(main.parse_report(bytes([3, 5, 2, 0, 10, 0]))[2], -10.0)

    def test_without_report_id(self):
        self.assertEqual(main.parse_report(bytes([4, 2, 0, 0x2C, 0x01])), (4, 2, 300.0))

    def test_garbage(self):
        self.assertIsNone(main.parse_report(b''))
        self.assertIsNone(main.parse_report(bytes([3, 4])))
        self.assertIsNone(main.parse_report(bytes([0, 0, 0, 0, 0, 0])))


class FindScale(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.orig = main.SYSFS_HIDRAW
        main.SYSFS_HIDRAW = self.tmp.name
        self.addCleanup(setattr, main, 'SYSFS_HIDRAW', self.orig)

    def add(self, name, hid_id, dev):
        d = os.path.join(self.tmp.name, name, 'device')
        os.makedirs(d)
        with open(os.path.join(d, 'uevent'), 'w') as f:
            f.write(f"DRIVER=hid-generic\nHID_ID={hid_id}\nHID_NAME=x\n")
        with open(os.path.join(self.tmp.name, name, 'dev'), 'w') as f:
            f.write(dev + "\n")

    def test_none(self):
        self.assertIsNone(main.find_scale())

    def test_picks_dymo_only(self):
        self.add('hidraw0', '0003:0000046D:0000C52B', '244:0')
        self.add('hidraw1', '0003:00000922:00008003', '244:1')
        self.assertEqual(main.find_scale(), ('hidraw1', (244, 1)))

    def test_half_removed_device_is_skipped(self):
        os.makedirs(os.path.join(self.tmp.name, 'hidraw0'))
        self.assertIsNone(main.find_scale())


class ReadLatest(unittest.TestCase):
    def setUp(self):
        self.r, self.w = os.pipe()
        os.set_blocking(self.r, False)
        self.addCleanup(os.close, self.r)

    def test_timeout(self):
        self.addCleanup(os.close, self.w)
        self.assertIsNone(main.read_latest(self.r, 0.01))

    def test_returns_data(self):
        self.addCleanup(os.close, self.w)
        os.write(self.w, bytes([3, 4, 2, 0, 5, 0]))
        self.assertEqual(main.read_latest(self.r, 0.5), bytes([3, 4, 2, 0, 5, 0]))

    def test_device_gone_raises(self):
        os.close(self.w)
        with self.assertRaises(OSError):
            main.read_latest(self.r, 0.5)


class Monitor(unittest.TestCase):
    def setUp(self):
        self.t = 0.0
        self.bridge = FakeBridge()
        self.mon = main.ScaleMonitor(self.bridge, now=lambda: self.t)
        self.mon.go_offline("Startup")

    def test_startup_publishes_offline(self):
        self.assertEqual(self.bridge.state[main.TOPIC_SCALE_STATUS], "offline")
        self.assertEqual(json.loads(self.bridge.state[main.TOPIC_WEIGHT])["status"], "Offline")

    def test_repeated_offline_is_not_republished(self):
        n = len(self.bridge.history)
        self.mon.go_offline("again")
        self.assertEqual(len(self.bridge.history), n)

    def test_weight_goes_online_and_dedupes(self):
        report = bytes([3, 4, 2, 0, 0x2C, 0x01])
        self.assertTrue(self.mon.handle_report(report))
        self.assertEqual(self.bridge.state[main.TOPIC_SCALE_STATUS], "online")
        self.assertEqual(json.loads(self.bridge.state[main.TOPIC_WEIGHT]),
                         {"weight": 300.0, "status": "Stable"})
        self.assertEqual(self.bridge.state[main.TOPIC_UNIT], "g")
        n = len(self.bridge.history)
        self.mon.handle_report(report)
        self.assertEqual(len(self.bridge.history), n)

    def test_offline_then_same_weight_is_republished(self):
        report = bytes([3, 4, 2, 0, 0x2C, 0x01])
        self.mon.handle_report(report)
        self.mon.go_offline("Scale disconnected")
        self.mon.handle_report(report)
        self.assertEqual(self.bridge.state[main.TOPIC_SCALE_STATUS], "online")
        self.assertEqual(json.loads(self.bridge.state[main.TOPIC_WEIGHT])["weight"], 300.0)
        self.assertEqual(self.bridge.state[main.TOPIC_UNIT], "g")

    def test_soft_off(self):
        idle = bytes([3, 3, 2, 0, 0, 0])
        self.mon.handle_report(idle)
        self.assertTrue(self.mon.online)
        self.t = main.DATA_TIMEOUT + 1
        self.mon.handle_report(idle)
        self.assertFalse(self.mon.online)
        self.assertEqual(self.bridge.state[main.TOPIC_SCALE_STATUS], "offline")
        # stays offline while the idle reports continue...
        self.t += 1
        self.mon.handle_report(idle)
        self.assertFalse(self.mon.online)
        # ...and wakes on a real reading
        self.mon.handle_report(bytes([3, 2, 2, 0, 0, 0]))
        self.assertTrue(self.mon.online)

    def test_bad_report(self):
        self.assertFalse(self.mon.handle_report(b'\x00\x00'))


class BridgeResync(unittest.TestCase):
    def test_reconnect_republishes_state(self):
        bridge = main.Bridge()
        sent = []
        bridge.client.publish = lambda topic, payload=None, qos=0, retain=False: sent.append((topic, payload))
        bridge.client.subscribe = lambda *a, **k: None
        bridge.set_state(main.TOPIC_SCALE_STATUS, "online")
        bridge.set_state(main.TOPIC_WEIGHT, '{"weight": 5}')
        sent.clear()
        bridge.on_connect(bridge.client, None, {}, 0)
        self.assertIn((main.TOPIC_BRIDGE_STATUS, "online"), sent)
        self.assertIn((main.TOPIC_SCALE_STATUS, "online"), sent)
        self.assertIn((main.TOPIC_WEIGHT, '{"weight": 5}'), sent)
        self.assertTrue(any(t.startswith("homeassistant/") for t, _ in sent))

    def test_refused_connection_publishes_nothing(self):
        bridge = main.Bridge()
        sent = []
        bridge.client.publish = lambda *a, **k: sent.append(a)
        bridge.on_connect(bridge.client, None, {}, 5)
        self.assertEqual(sent, [])


if __name__ == '__main__':
    unittest.main()
