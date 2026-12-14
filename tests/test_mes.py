"""Request fields, conflicting values, structured outputs and template privacy."""

import unittest
from app import mes


class MesFields(unittest.TestCase):
    def test_command_envelope(self):
        row = mes.analyze(
            """[2026-12-02 18:00:01 tid=-12] [INFO] ExecuteTaskCmd protocol. cmd={
        "taskId":123456789123456,"subType":"pi_text_amend","woCode":"WO-002",
        "basic_info":{"station":"ZD0001","session":"private"},
        "cmdParam":{"actualPosition":"Sheet6_H17","tagId":"H17","customPropObj":{"cell_show":{"var_id":-1}}}
        } - ../logic.cpp:1""",
            "INFO",
        )
        self.assertEqual(
            row,
            dict(
                mes_version=mes.VERSION,
                task_id="123456789123456",
                sub_type="pi_text_amend",
                wo_code="WO-002",
                station="ZD0001",
                actual_position="Sheet6_H17",
                tag_id="H17",
                var_id="-1",
                event="命令请求",
            ),
        )

    def test_order_aliases_exclude_joins_batches_and_ambiguous_lists(self):
        for line in (
            "a.C_WO_CODE = 'WO-008'",
            "工单号：WO-008",
            "wo_code=WO-008",
            '{"woCode":"WO-008","batch_num":"B001"}',
            '{"data":{"wo_code":"WO-008"}}',
        ):
            self.assertEqual(mes.fields(line), {"wo_code": "WO-008"})
        for line in (
            "a.C_WO_CODE=b.C_WO_CODE",
            "erp_wo_code=WO-009 batch_num=WO-001",
            '{"woCode":"A","wo_code":"B"}',
            "woCode=A woCode=B",
            '{"rows":[{"woCode":"A","taskId":3},{"woCode":"B","taskId":1}]}',
            '[{"woCode":"A"},{"woCode":"B"}]',
            '{"note":"woCode=X taskId=3"}',
        ):
            self.assertEqual(mes.fields(line), {})
        self.assertEqual(
            mes.fields("lockWS=ZD01, WS=ZD02"),
            {"station": "ZD02", "lock_station": "ZD01"},
        )

    def test_return_fields_are_distinct_and_keep_zero(self):
        self.assertEqual(mes.fields("err_code = 50100001"), {"err_code": "50100001"})
        self.assertEqual(
            mes.fields('{"error_code":50100001,"rw_error_code":0}'),
            {"error_code": "50100001", "rw_error_code": "0"},
        )
        for value, state in [
            ("null", "empty"),
            ('""', "empty"),
            ("0", "present"),
            ("false", "present"),
        ]:
            self.assertEqual(
                mes.fields('{"read_error":0,"value":' + value + "}"),
                {"read_error": "0", "value_state": state},
            )
        self.assertEqual(mes.fields('{"read_error":1}')["value_state"], "missing")

    def test_classification_preserves_unfamiliar_failures(self):
        a = mes.analyze("unavailable 123 session=private - ../a.cpp:71", "ERROR")
        b = mes.analyze("unavailable 456 session=another - ../a.cpp:71", "ERROR")
        self.assertEqual(a["log_template"], b["log_template"])
        self.assertNotIn("private", str(a))
        self.assertNotIn("error_type", mes.analyze('{"message":"暂存超时"}', "INFO"))
        self.assertEqual(
            mes.analyze("UpdateVarValAfterAmend setValue FAILED, var_id=-1", "ERROR")[
                "error_type"
            ],
            "变量写入失败",
        )
