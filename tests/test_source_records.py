import json
import unittest
from datetime import datetime
from pathlib import Path


class SourceRecordsTest(unittest.TestCase):
    def setUp(self):
        path = Path(__file__).resolve().parents[1] / "data" / "source_records.json"
        self.data = json.loads(path.read_text(encoding="utf-8"))

    def instant(self, value):
        instant = datetime.fromisoformat(value)
        self.assertIsNotNone(instant.utcoffset())
        return instant

    def test_source_documents_agree(self):
        load = self.data["loading"][0]
        self.assertLess(set(load["actually_loaded"]), set(load["planned"]))
        a, c, b = self.data["temperature"]
        self.assertLess(self.instant(a["end"]), self.instant(c["start"]))
        self.assertEqual((b["start"], b["end"]), (a["end"], c["start"]))
        lots = [r for r in self.data["lots"] if r["pallet_id"] in load["actually_loaded"]]
        self.assertLess(lots[1]["max_c"], b["max_c"])
        self.assertLess(b["max_c"], lots[0]["max_c"])

