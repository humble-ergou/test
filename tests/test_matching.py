import sys
import unittest
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import grab_12306 as grab  # noqa: E402


def make_row(
    code: str,
    from_code: str,
    to_code: str,
    depart: str,
    seat30: str,
    arrive: str = "17:00",
) -> str:
    parts = [""] * 59
    parts[0] = "SECRET"
    parts[1] = "预订"
    parts[2] = f"0h000{code}00"
    parts[3] = code
    parts[4] = "VAB"
    parts[5] = "WHN"
    parts[6] = from_code
    parts[7] = to_code
    parts[8] = depart
    parts[9] = arrive
    parts[10] = "06:00"
    parts[13] = "20270107"
    parts[30] = seat30
    return "|".join(parts)


class MatchingTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.config = grab.load_config(ROOT / "config.json")
        cls.config["travel_date"] = "2027-01-07"
        cls.station_map = {
            "CRT": "长春西",
            "CCT": "长春",
            "FEP": "白沟",
            "IQP": "雄安",
            "FWP": "白洋淀",
        }

    def test_second_class_only_and_filters(self):
        rows = [
            make_row("T1276", "CRT", "IQP", "09:58", "有"),
            make_row("T1300", "CRT", "IQP", "09:30", "无"),
            make_row("T1400", "CRT", "IQP", "08:59", "5"),
            make_row("T1500", "CRT", "FEP", "10:30", "有"),
            make_row("T1600", "CRT", "FWP", "11:00", "有"),
            make_row("T1700", "CRT", "IQP", "12:00", "候补"),
        ]
        trains = grab.parse_trains(rows, self.station_map, self.config)
        matched = grab.matching_trains(trains, self.config)
        # matching_trains 返回所有符合区间/时间的车次，抢票循环再只取有票的车次。
        self.assertEqual(
            [t.code for t in matched], ["T1300", "T1276", "T1500", "T1700"]
        )
        available = [t for t in matched if t.second_class_available]
        self.assertEqual([t.code for t in available], ["T1276", "T1500"])

    def test_seat_availability_values(self):
        self.assertTrue(grab.is_seat_available("有"))
        self.assertTrue(grab.is_seat_available("4"))
        self.assertFalse(grab.is_seat_available("0"))
        self.assertFalse(grab.is_seat_available("无"))
        self.assertFalse(grab.is_seat_available("候补"))
        self.assertFalse(grab.is_seat_available("--"))
        self.assertFalse(grab.is_seat_available(""))

    def test_sale_time_is_fifteen_days_inclusive(self):
        import logging

        logger = logging.getLogger("test-sale")
        sale_dt = grab.compute_sale_datetime(
            date(2027, 1, 7),
            self.config,
            {"长春": "12:00", "长春西": "12:00"},
            logger,
        )
        self.assertEqual(
            sale_dt.strftime("%Y-%m-%d %H:%M:%S"), "2026-12-24 12:00:00"
        )


if __name__ == "__main__":
    unittest.main()
