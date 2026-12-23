"""Recovery is read-only with respect to instruments. Never replay device commands."""
from __future__ import annotations

import json
from datetime import datetime, timezone

from combined_test.aging_archive import AgingArchive, atomic_json
from combined_test.excel_export import save_aging_records
from .device_aliases import resource_field
from .station_support import aging_record_times_s


class AgingRecovery:
    def __init__(self, station):
        self.root = station._journal_root
        self.guard = station.backend.settings.path.parent / "output-uncertain.json"
        self.locked = self.guard.exists()
        self.supply = ""
        if self.locked:
            try:
                config = json.loads(self.guard.read_text(encoding="utf-8"))
                self.supply = self._supply_label(config)
            except (ValueError, KeyError, TypeError, OSError):
                self.supply = "上次电源身份未确认"
        self.last_report = ""
        self.items = []
        self.refresh()

    def refresh(self):
        items = []
        for marker in sorted((self.root / "aging-pending").glob("*.json")):
            try:
                archive = AgingArchive(marker, json.loads(marker.read_text(encoding="utf-8")))
                schedule = aging_record_times_s(archive.metadata["settings"])
                info = archive.inspect(schedule)
                items.append((archive, info))
            except Exception as exc:
                items.append((None, {"id": marker.stem, "warning": str(exc), "path": str(marker)}))
        self.items = items

    @staticmethod
    def _supply_label(config):
        kind = config["powerSupplyKind"]
        address = f" · 地址 {config['azAddress']:X}" if kind == "az" else ""
        return f"{kind.upper()} · {config[resource_field(kind)]}{address} · SN {config['sn']}"

    def arm(self, config):
        if self.locked:
            raise RuntimeError("上次输出状态未知，请先核查实体电源")
        self.supply = self._supply_label(config)
        atomic_json(self.guard, config)

    def confirmed(self):
        if not self.locked:
            try:
                self.guard.unlink(missing_ok=True)
            except OSError:
                # A stale marker is conservative. Never turn a disk error into another OFF.
                self.locked = True

    def execute(self, action, args):
        if action == "recovery.confirmOff":
            if not self.locked or args.get("panelOff") is not True:
                raise ValueError("请核查实体电源面板，确认输出关闭")
            now = datetime.now(timezone.utc)
            atomic_json(self.root / f"panel-off-{now:%Y%m%d%H%M%S%f}.json",
                        {"operatorConfirmedAt": now.isoformat(), "supply": self.supply})
            self.guard.unlink(missing_ok=True)
            self.locked = False
        elif action == "recovery.export":
            archive = next((a for a, i in self.items if i["id"] == args.get("id")), None)
            if archive is None:
                raise ValueError("老化记录不可用，请重新检查文件")
            self.last_report = archive.recover(aging_record_times_s(archive.metadata["settings"]), save_aging_records)
            self.refresh()
        elif action == "recovery.refresh":
            self.refresh()
        else:
            raise ValueError("未知恢复操作")

    def snapshot(self):
        return {"locked": self.locked, "supply": self.supply, "records": [info for _, info in self.items],
                "report": self.last_report}
