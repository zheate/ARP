from __future__ import annotations

import unittest
from unittest.mock import MagicMock, patch

from combined_test.tdk_power_supply import list_tdk_serial_resources
from tools.visa_session import VisaResourceManagerPool


class FakeResourceManager:
    def __init__(self) -> None:
        self.close_count = 0

    def close(self) -> None:
        self.close_count += 1


class InvalidVisaObject(Exception):
    error_code = -1073807346


class VisaResourceManagerPoolTests(unittest.TestCase):
    def test_detached_resource_does_not_discard_tdk_ports_or_block_next_scan(self) -> None:
        detached = MagicMock(session=10)
        detached.close.side_effect = InvalidVisaObject()
        valid = MagicMock()
        manager = MagicMock()
        manager.list_resources.return_value = ("ASRL6::INSTR",)
        manager.list_opened_resources.return_value = [detached, valid]

        def close_manager():
            if detached.session is not None:
                raise InvalidVisaObject()

        manager.close.side_effect = close_manager
        next_manager = MagicMock()
        next_manager.list_resources.return_value = ("ASRL9::INSTR",)
        pool = VisaResourceManagerPool(iter([manager, next_manager]).__next__)
        with patch("tools.visa_session._default_pool", pool):
            self.assertEqual(list_tdk_serial_resources(), ["ASRL6::INSTR"])
            self.assertEqual(list_tdk_serial_resources(), ["ASRL9::INSTR"])
        self.assertIsNone(detached.session)
        valid.close.assert_called_once()
        self.assertEqual(manager.close.call_count, 2)
        next_manager.close.assert_called_once()

    def test_other_close_errors_and_persistent_invalid_manager_propagate(self) -> None:
        for error in (RuntimeError("transport error"), InvalidVisaObject()):
            with self.subTest(error=error):
                manager = MagicMock()
                manager.close.side_effect = error
                pool = VisaResourceManagerPool(lambda: manager)
                with self.assertRaises(type(error)):
                    pool.release(pool.acquire())
                self.assertEqual(manager.close.call_count, 2 if isinstance(error, InvalidVisaObject) else 1)

    def test_manager_stays_open_until_last_device_releases_it(self) -> None:
        managers: list[FakeResourceManager] = []

        def make_manager() -> FakeResourceManager:
            manager = FakeResourceManager()
            managers.append(manager)
            return manager

        pool = VisaResourceManagerPool(make_manager)
        tdk_manager = pool.acquire()
        power_meter_manager = pool.acquire()

        self.assertIs(tdk_manager, power_meter_manager)
        pool.release(power_meter_manager)
        self.assertEqual(tdk_manager.close_count, 0)

        pool.release(tdk_manager)
        self.assertEqual(tdk_manager.close_count, 1)

    def test_new_manager_is_created_after_all_users_release_previous_one(self) -> None:
        managers: list[FakeResourceManager] = []

        def make_manager() -> FakeResourceManager:
            manager = FakeResourceManager()
            managers.append(manager)
            return manager

        pool = VisaResourceManagerPool(make_manager)
        first = pool.acquire()
        pool.release(first)
        second = pool.acquire()

        self.assertIsNot(first, second)
        self.assertEqual(len(managers), 2)
        pool.release(second)


if __name__ == "__main__":
    unittest.main()
