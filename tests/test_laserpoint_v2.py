"""Replay PcPlug B2/Ub07 wire data without opening a serial port."""
import unittest
from unittest.mock import patch

from combined_test.devices import PowerMeterReaderThread
from combined_test.models import PowerMeterSettings
from tools import power_meter_mvp as drivers


FRAME = b"#A-\x00\x10-\x00\xa0t185Y003;"


class V2Port:
    def __init__(self):
        self.values = {
            "*SERNU": "#S162631", "*FHV": "#HB2FUb07", "*KEFUN": "#K05",
            "*WSENS": "#W000.02548", "*FSSCH": "#f02250.0", "*COTEB": "#Q001.0000",
            "*L925": "#LH00940", "*CF925": "#CH00.973",
            "*L1064": "#LI01064", "*CFLYAG": "#CI01.000",
        }
        self.frames = [FRAME, FRAME]
        for tag, name in zip("ABCDEFG", ("200", "266", "355", "532", "625", "700", "835")):
            self.values["*L" + name] = f"#L{tag}{int(name):05d}"
            self.values["*CF" + name] = f"#C{tag}00.957"
        self.pending = b""
        self.writes = []
        self.acks = []
        self.closed = False

    def query(self, cmd):
        return self.values.get(cmd, "??")

    @property
    def bytes_in_buffer(self):
        return len(self.pending)

    def write(self, cmd):
        self.writes.append(cmd)
        if cmd == "*DATA" and self.acks:
            self.pending += self.acks.pop(0)
            return
        self.pending += {"*DATA": b"#DATA;", "*COMMAND": b"#COMMAND;"}.get(cmd, b"??;")

    def read(self):
        return self.read_bytes(len(self.pending)).decode()

    def read_bytes(self, size):
        while len(self.pending) < size:
            self.pending += self.frames.pop(0)
        buf, self.pending = self.pending[:size], self.pending[size:]
        return buf

    def close(self):
        self.closed = True


class PcPlugV2Tests(unittest.TestCase):
    def setUp(self):
        self.port = V2Port()
        visa = self.enterContext(patch.object(drivers, "acquire_visa_resource_manager"))
        visa.return_value.open_resource.return_value = self.port
        self.enterContext(patch.object(drivers, "release_visa_resource_manager"))

    def acquire(self, wavelength=976):
        reader = PowerMeterReaderThread(PowerMeterSettings(
            resource="ASRL8::INSTR", wavelength_nm=wavelength, software_gain=1.04,
            interval_ms=50, stable_window_s=5, stability_limit_percent=0.2,
            driver_kind="laserpoint", serial_number="162631", relative_zero_offset_w=0.1,
        ))
        errors, samples = [], []
        self.ready = []
        reader.ready.connect(lambda: self.ready.append(True))
        reader.failed.connect(errors.append)
        reader.reading.connect(lambda sample: (samples.append(sample), reader.stop()))
        reader.run()
        self.assertTrue(self.port.closed)
        return errors, samples

    def test_reader_uses_stream_and_calibration_before_zero_and_software_gain(self):
        errors, samples = self.acquire()
        self.assertEqual(errors, [])
        self.assertEqual(self.ready, [True])
        self.assertEqual(self.port.writes, ["*DATA", "*COMMAND"])
        self.assertEqual(len(samples), 1)
        coefficient = 0.973 + 36 / 124 * 0.027
        watts = -160 * 4 / 31456.8 * coefficient / 0.02548
        self.assertAlmostEqual(samples[0].raw_power_w, watts, places=13)
        self.assertAlmostEqual(samples[0].power_w, (watts - 0.1) * 1.04, places=13)

    def test_missing_ack_requires_confirmed_stop_before_one_restart(self):
        self.port.acks = [b"#DATA#"]
        errors, samples = self.acquire()
        self.assertEqual(errors, [])
        self.assertEqual(len(samples), 1)
        self.assertEqual(self.port.writes, ["*DATA", "*COMMAND"] * 2)

    def test_persistent_missing_ack_never_reports_ready(self):
        self.port.acks = [b"#DATA#"] * 2
        errors, samples = self.acquire()
        self.assertTrue(errors)
        self.assertEqual(self.ready, [])
        self.assertFalse(samples)
        self.assertEqual(self.port.writes, ["*DATA", "*COMMAND"] * 2)

    def test_wide_channel_binary_delimiter_and_exact_calibration(self):
        # 0x3b is also the ASCII terminator, here it is an ADC byte.
        self.port.frames = [FRAME, b"#A+\x3b\x00+\xff\xff" + FRAME[8:]]
        errors, samples = self.acquire(1064)
        self.assertEqual(errors, [])
        self.assertAlmostEqual(samples[0].raw_power_w, 0x3b00 * 4 / 3145.68 / 0.02548)

    def test_invalid_frame_stops_stream_without_publishing(self):
        for frame in (FRAME[:-4]+b"011;", FRAME[:-4]+b"002;", FRAME.replace(b"t", b"!")):
            with self.subTest(frame=frame):
                self.port.frames = [frame]
                errors, samples = self.acquire()
                self.assertTrue(errors)
                self.assertFalse(samples)
                self.assertEqual(self.ready, [])
                self.assertEqual(self.port.writes[-2:], ["*DATA", "*COMMAND"])

    def test_unknown_mode_and_invalid_calibration_never_start_stream(self):
        for name, value in (("*KEFUN", "#K06"), ("*WSENS", "#W000.00000"),
                            ("*CF925", "#CH00.000"), ("*CFLYAG", "#CH01.000")):
            with self.subTest(name=name), patch.dict(self.port.values, {name: value}):
                errors, samples = self.acquire()
                self.assertTrue(errors)
                self.assertFalse(samples)
                self.assertEqual(self.port.writes, [])
