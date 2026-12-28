import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from server import AppError, WarehouseStore


PROJECT_TEMP = Path(__file__).resolve().parents[1] / ".test-tmp"
PROJECT_TEMP.mkdir(exist_ok=True)


class FCR2BImportTests(unittest.TestCase):
    """FC-R2-20261228 B21–B30：CSV 导入严格解析、重复/冲突拒绝、期初库存与单价舍入。"""

    def setUp(self):
        self.temp = TemporaryDirectory(dir=PROJECT_TEMP)
        self.store = WarehouseStore(Path(self.temp.name) / "fc_r2_b.db", seed=False)

    def tearDown(self):
        self.temp.cleanup()

    def make_part(self, code="P-1", **extra):
        payload = {"code": code, "name": f"测试件{code}", "stock": 10, "min_stock": 5, "unit_price": 2}
        payload.update(extra)
        return self.store.create_part(payload)

    def parts_by_code(self):
        return {item["code"]: item for item in self.store.list_parts()}

    # B21 规范字段/属性列重复整段拒绝并标出两列
    def test_b21_duplicate_canonical_columns_rejected(self):
        with self.assertRaises(AppError) as ctx:
            self.store.import_parts_csv("code,stock,库存\nX,1,9\n", apply_stock=True)
        message = str(ctx.exception)
        self.assertIn("表头字段冲突", message)
        self.assertIn("stock", message)
        self.assertIn("库存", message)
        self.assertEqual(self.store.list_parts(), [])
        self.store.save_attr_template({"fields": [{"key": "color", "label": "颜色", "type": "text"}]})
        with self.assertRaises(AppError) as ctx2:
            self.store.import_parts_csv("编码,属性:颜色,attr:color\nY,红,蓝\n")
        message2 = str(ctx2.exception)
        self.assertIn("属性:颜色", message2)
        self.assertIn("attr:color", message2)
        self.assertIn("custom:color", message2)
        self.assertEqual(self.store.list_parts(), [])
        ok = self.store.import_parts_csv("编码,名称,库存\nZ,正常件,5\n", apply_stock=True)
        self.assertEqual(ok["errors"], [])
        self.assertEqual(self.parts_by_code()["Z"]["stock"], 5)

    # B22 物理行长短行拒绝，合法带引号逗号保留
    def test_b22_row_width_checked_and_quoted_comma_kept(self):
        text = 'code,name,note\nA,正常,"a,b"\nB,短行\nC,多列,1,2\n'
        result = self.store.import_parts_csv(text)
        self.assertEqual(result["created"], 1)
        self.assertEqual([err["line"] for err in result["errors"]], [3, 4])
        self.assertIn("错列", result["errors"][0]["message"])
        self.assertIn("缺少", result["errors"][0]["message"])
        self.assertIn("多出", result["errors"][1]["message"])
        parts = self.parts_by_code()
        self.assertEqual(set(parts), {"A"})
        self.assertEqual(parts["A"]["note"], "a,b")

    # B23 额外列给出可读行级错误且不中断其他合法记录
    def test_b23_extra_columns_row_error_not_crash(self):
        result = self.store.import_parts_csv("code,name\n,,\n,,extra\nA,正常\nB,合法\n")
        self.assertEqual(result["created"], 2)
        self.assertEqual(len(result["errors"]), 1)
        error = result["errors"][0]
        self.assertEqual(error["line"], 3)
        self.assertIn("错列", error["message"])
        self.assertIn("extra", error["message"])
        self.assertEqual(set(self.parts_by_code()), {"A", "B"})

    # B24 未闭合引号整段拒绝，合法多行备注保留
    def test_b24_unclosed_quote_rejected_whole_segment(self):
        with self.assertRaises(AppError) as ctx:
            self.store.import_parts_csv('code,name,note\nA,正常,"第一行\n第二行"\nB,未闭合,"oops\nC,后续,值\n')
        self.assertIn("未闭合的引号", str(ctx.exception))
        self.assertIn("第 4 行", str(ctx.exception))
        self.assertEqual(self.store.list_parts(), [])
        ok = self.store.import_parts_csv('code,name,note\nA,正常,"第一行\n第二行"\nB,次行,x\n')
        self.assertEqual(ok["errors"], [])
        parts = self.parts_by_code()
        self.assertEqual(parts["A"]["note"], "第一行\n第二行")
        self.assertEqual(parts["B"]["note"], "x")

    # B25 未定义属性列列出名称与模板版本；普通未知列仍忽略
    def test_b25_unknown_attribute_columns_reported(self):
        template = self.store.save_attr_template({"fields": [{"key": "color", "label": "颜色", "type": "text"}]})
        with self.assertRaises(AppError) as ctx:
            self.store.import_parts_csv("编码,名称,属性:颜色,属性:产地\nA,件,红,中国\n")
        message = str(ctx.exception)
        self.assertIn("属性:产地", message)
        self.assertIn("属性模板版本", message)
        self.assertIn(template["updated_at"], message)
        self.assertEqual(self.store.list_parts(), [])
        ok = self.store.import_parts_csv("编码,名称,入库,出库\nA,件,3,2\n")
        self.assertEqual(ok["created"], 1)
        self.assertEqual(ok["errors"], [])

    # B26 资料模式新建库存为 0；显式 apply_stock 建立期初库存；已有编码照常盘点调整
    def test_b26_metadata_mode_never_sets_stock(self):
        r0 = self.store.import_parts_csv("编码,名称,库存\nN1,新品,5\n")
        self.assertEqual(r0["created"], 1)
        self.assertEqual(r0["initial"], 0)
        self.assertEqual(self.parts_by_code()["N1"]["stock"], 0)
        r1 = self.store.import_parts_csv("编码,名称,库存\nN2,期初,5\n", apply_stock=True)
        self.assertEqual(r1["initial"], 1)
        self.assertEqual(self.parts_by_code()["N2"]["stock"], 5)
        r2 = self.store.import_parts_csv("编码,名称,库存\nN2,改名,99\n")
        self.assertEqual(r2["updated"], 1)
        self.assertEqual(r2["adjusted"], 0)
        current = self.parts_by_code()["N2"]
        self.assertEqual(current["name"], "改名")
        self.assertEqual(current["stock"], 5)
        r3 = self.store.import_parts_csv("编码,库存\nN2,7\n", apply_stock=True)
        self.assertEqual(r3["adjusted"], 1)
        self.assertEqual(self.parts_by_code()["N2"]["stock"], 7)

    # B27 同文件同编码不一致全部拒绝并列行号；完全一致去重；版本校验不放宽
    def test_b27_duplicate_code_rows_in_same_file(self):
        conflict = self.store.import_parts_csv("编码,名称\nX,苹果\nX,香蕉\n")
        self.assertEqual(conflict["created"], 0)
        self.assertEqual([err["line"] for err in conflict["errors"]], [2, 3])
        self.assertIn("2、3", conflict["errors"][0]["message"])
        self.assertIn("不一致", conflict["errors"][0]["message"])
        self.assertEqual(self.store.list_parts(), [])
        dedup = self.store.import_parts_csv("编码,名称\nY,梨\nY,梨\n")
        self.assertEqual(dedup["created"], 1)
        self.assertEqual(dedup["duplicates"], 1)
        self.assertEqual(dedup["errors"], [])
        self.assertEqual(self.parts_by_code()["Y"]["name"], "梨")
        part = self.make_part("V1", stock=3)
        stale = part["version"]
        self.store.adjust_stock(part["id"], {"stock": 4, "version": stale, "reason": "调整"})
        versioned = self.store.import_parts_csv(f"编码,名称,版本\nV1,旧表改名,{stale}\n")
        self.assertEqual(versioned["updated"], 0)
        self.assertEqual(len(versioned["errors"]), 1)
        self.assertEqual(self.parts_by_code()["V1"]["name"], part["name"])

    # B28 空行、多行、错误行的物理行号准确
    def test_b28_physical_line_numbers_with_blank_and_multiline(self):
        text = 'code,name,note\n\nA,正常,"第一行\n第二行"\n\nB,短\nC,合法,备注\n'
        result = self.store.import_parts_csv(text)
        self.assertEqual(result["created"], 2)
        self.assertEqual([(err["line"], err["line_end"]) for err in result["errors"]], [(6, 6)])
        bad = 'code,name,stock,note\nA,甲,1,"x\ny"\nB,乙,abc,\n'
        result2 = self.store.import_parts_csv(bad)
        self.assertEqual(len(result2["errors"]), 1)
        # 物理行号语义：_line 为记录起始物理行（表头=1，A 的引号内换行占 2–3 行，B 起始=第 4 行）
        self.assertEqual((result2["errors"][0]["line"], result2["errors"][0]["line_end"]), (4, 4))
        self.assertEqual(result2["errors"][0]["code"], "B")

    # B29 超长字段转为可读导入错误，既有库存不变
    def test_b29_oversized_field_rejected_before_write(self):
        part = self.make_part("KEEP", stock=5)
        big = "x" * 140000
        with self.assertRaises(AppError) as ctx:
            self.store.import_parts_csv('code,name,stock,note\nKEEP,改名,9,"' + big + '"\n')
        message = str(ctx.exception)
        self.assertIn("超长字段", message)
        self.assertIn("131072", message)
        current = self.parts_by_code()["KEEP"]
        self.assertEqual(current["stock"], part["stock"])
        self.assertEqual(current["name"], part["name"])

    # B30 单价两位小数四舍五入（2.675 → 2.68），CSV/表单/汇总一致
    def test_b30_unit_price_half_up_two_decimals(self):
        created = self.store.create_part({"code": "R1", "name": "舍入", "stock": 10, "unit_price": 2.675})
        self.assertEqual(created["unit_price"], 2.68)
        self.assertEqual(self.store.create_part({"code": "R2", "name": "下界", "stock": 0, "unit_price": 2.674})["unit_price"], 2.67)
        self.assertEqual(self.store.create_part({"code": "R3", "name": "进位", "stock": 0, "unit_price": 1.005})["unit_price"], 1.01)
        csv_result = self.store.import_parts_csv("编码,名称,单价\nR4,CSV 价,2.675\n")
        self.assertEqual(csv_result["errors"], [])
        self.assertEqual(self.parts_by_code()["R4"]["unit_price"], 2.68)
        summary = self.store.summary()
        expected = round(10 * 2.68, 4)
        self.assertEqual(summary["total_value"], expected)
        with self.assertRaises(AppError):
            self.store.create_part({"code": "R5", "name": "负价", "unit_price": -0.01})


if __name__ == "__main__":
    unittest.main()
