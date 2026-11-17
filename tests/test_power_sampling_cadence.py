"""Exercise the real acquisition loop under bounded Windows wait overshoot."""
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from combined_test.devices import PowerMeterReaderThread
from combined_test.models import PowerMeterSettings


class PowerSamplingCadenceTests(unittest.TestCase):
    def test_small_wait_overshoot_does_not_reset_the_sampling_clock(self):
        clock = [0.0]

        class StopEvent:
            stopped = False

            def is_set(self):
                return self.stopped

            def set(self):
                self.stopped = True

            def wait(self, seconds):
                clock[0] += seconds + 0.012
                return self.stopped

        class Meter:
            device_type = 'test'
            probe_serial_number = '222483'

            def __init__(self, resource):
                pass

            def test(self):
                return 'OK'

            def set_power_mode(self):
                pass

            def set_gain_mode(self, value):
                pass

            def set_wavelength(self, value):
                pass

            def close(self):
                pass

            def read_power_w(self):
                clock[0] += 0.043
                return 1.0

        reader = PowerMeterReaderThread(PowerMeterSettings(
            resource='SIMULATED', wavelength_nm=974, software_gain=1,
            interval_ms=50, stable_window_s=3, stability_limit_percent=0.2,
            driver_kind='laserpoint', serial_number='222483'))
        reader._stop_requested = StopEvent()
        timestamps, failures = [], []

        def receive(reading):
            timestamps.append(reading.elapsed_s)
            if len(timestamps) == 40:
                reader.stop()

        reader.reading.connect(receive)
        reader.failed.connect(failures.append)
        module = SimpleNamespace(CaihuangPowerMeter=Meter, LaserPointPowerMeter=Meter,
                                 normalize_resource=str)
        with patch.dict(sys.modules, {'tools.power_meter_mvp': module}), patch(
            'combined_test.devices.time.monotonic', side_effect=lambda: clock[0]):
            reader.run()
        self.assertEqual(failures, [])
        self.assertEqual(len(timestamps), 40)
        average = (timestamps[-1]-timestamps[0])/(len(timestamps)-1)
        self.assertLess(average, 0.051)
        self.assertGreater(average, 0.049)


if __name__ == '__main__':
    unittest.main()
