import unittest
from core import msgclass

XML = '''wxid_x:
<msg>
	<location x="22.963684" y="113.378487" scale="15" label="广东省广州市番禺区市新路205号" poiname="菜湘村.湖南土菜馆(蔡二村店)" poiCategoryTips="美食:中餐厅" poiPriceTips="50" poiBusinessHour="10:00-22:00" cityname="广州市" />
</msg>'''


class Loc(unittest.TestCase):
    def test_parse(self):
        l = msgclass.parse_location(XML)
        self.assertEqual(l["name"], "菜湘村.湖南土菜馆(蔡二村店)")
        self.assertAlmostEqual(l["lat"], 22.963684)
        self.assertAlmostEqual(l["lng"], 113.378487)
        self.assertEqual(l["price"], "50")

    def test_text_and_classify(self):
        l = msgclass.parse_location(XML)
        self.assertIn("菜湘村", msgclass.location_text(l))
        cat, _n, meta = msgclass.classify(48, XML)
        self.assertEqual(cat, "location")
        self.assertEqual(meta["location"]["city"], "广州市")

    def test_no_location(self):
        self.assertEqual(msgclass.parse_location("<msg/>"), {})
        self.assertEqual(msgclass.location_text({}), "[位置]")


if __name__ == "__main__":
    unittest.main()
