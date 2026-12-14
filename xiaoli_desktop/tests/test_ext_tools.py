# -*- coding: utf-8 -*-
"""扩展工具框架测试：manifest 校验 / 目录扫描 / 参数替换 / 参数校验 /
script 与 http 执行器（file:// 走本地路径，零网络依赖）/ 安全边界。"""
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from xiaoli_app import ext_tools


def good_manifest(**over):
    m = {
        "name": "query_grade",
        "description": "查询成绩",
        "kind": "query",
        "params": {"student_id": {"type": "string", "description": "学号",
                                  "required": True}},
        "exec": {"type": "http", "url": "https://example.com/api/{{student_id}}"},
    }
    m.update(over)
    return m


class TestParseManifest(unittest.TestCase):
    def test_valid(self):
        spec, err = ext_tools.parse_manifest(good_manifest())
        self.assertIsNone(err)
        self.assertEqual(spec.tool_name, "ext_query_grade")
        self.assertEqual(spec.kind, "query")
        self.assertTrue(spec.enabled)

    def test_name_rules(self):
        for bad in ("", "QueryGrade", "1abc", "ab", "a" * 40, "a-b"):
            spec, err = ext_tools.parse_manifest(good_manifest(name=bad))
            self.assertIsNone(spec, f"name={bad!r} 应拒载")
        spec, err = ext_tools.parse_manifest(good_manifest(name="a1_b2"))
        self.assertIsNone(err)

    def test_description_required_and_cap(self):
        spec, err = ext_tools.parse_manifest(good_manifest(description="  "))
        self.assertIsNone(spec)
        spec, err = ext_tools.parse_manifest(good_manifest(description="x" * 400))
        self.assertIsNone(spec)

    def test_kind_enum(self):
        spec, err = ext_tools.parse_manifest(good_manifest(kind="fire"))
        self.assertIsNone(spec)
        spec, _ = ext_tools.parse_manifest(good_manifest(kind="action"))
        self.assertEqual(spec.kind, "action")
        spec, _ = ext_tools.parse_manifest(good_manifest(kind=None))
        self.assertEqual(spec.kind, "query")

    def test_exec_required(self):
        spec, err = ext_tools.parse_manifest(good_manifest(exec=None))
        self.assertIsNone(spec)
        spec, err = ext_tools.parse_manifest(good_manifest(exec={"type": "ftp"}))
        self.assertIsNone(spec)
        spec, err = ext_tools.parse_manifest(good_manifest(
            exec={"type": "http"}))
        self.assertIsNone(spec)  # http 缺 url
        spec, err = ext_tools.parse_manifest(good_manifest(
            exec={"type": "script"}))
        self.assertIsNone(spec)  # script 缺文件名

    def test_timeout_cap_clamped(self):
        spec, _ = ext_tools.parse_manifest(good_manifest(
            exec={"type": "http", "url": "https://x/", "timeout_s": 999}))
        self.assertEqual(spec.timeout_s, ext_tools._MAX_TIMEOUT_S)
        spec, _ = ext_tools.parse_manifest(good_manifest(
            exec={"type": "http", "url": "https://x/", "output_cap": 10 ** 6}))
        self.assertEqual(spec.output_cap, ext_tools._MAX_OUTPUT_CAP)

    def test_enabled_flag(self):
        spec, _ = ext_tools.parse_manifest(good_manifest(enabled=False))
        self.assertFalse(spec.enabled)
        spec, _ = ext_tools.parse_manifest(good_manifest(enabled=None))
        self.assertTrue(spec.enabled)

    def test_params_cap(self):
        params = {f"p{i}": {"type": "string"} for i in range(11)}
        spec, err = ext_tools.parse_manifest(good_manifest(params=params))
        self.assertIsNone(spec)


class TestLoadDir(unittest.TestCase):
    def test_skip_bad_files_and_dedupe(self):
        with tempfile.TemporaryDirectory() as d:
            with open(os.path.join(d, "a.json"), "w", encoding="utf-8") as f:
                json.dump(good_manifest(), f)
            with open(os.path.join(d, "b.json"), "w", encoding="utf-8") as f:
                f.write("{broken")
            with open(os.path.join(d, "c.json"), "w", encoding="utf-8") as f:
                json.dump(good_manifest(), f)  # 与 a 同名 → 去重
            with open(os.path.join(d, "ignore.txt"), "w", encoding="utf-8") as f:
                f.write("not json")
            specs, errors = ext_tools.load_ext_tools(d)
            self.assertEqual([s.name for s in specs], ["query_grade"])
            self.assertTrue(any("b.json" in e for e in errors))
            self.assertTrue(any("重复" in e for e in errors))

    def test_missing_dir_empty(self):
        specs, errors = ext_tools.load_ext_tools(
            os.path.join(tempfile.gettempdir(), "no_such_dir_xyz"))
        self.assertEqual((specs, errors), ([], []))


class TestSubstitute(unittest.TestCase):
    def test_whole_placeholder_keeps_type(self):
        out, miss = ext_tools.substitute(
            {"n": "{{count}}", "s": "id={{count}}", "flag": "{{on}}"},
            {"count": 5, "on": True, "_types": {"count": "number",
                                                "on": "boolean"}},
            {})
        self.assertEqual(out["n"], 5)
        self.assertEqual(out["s"], "id=5")
        self.assertTrue(out["flag"])
        self.assertEqual(miss, [])

    def test_secrets_and_missing(self):
        out, miss = ext_tools.substitute(
            {"h": "Bearer ${secrets.k1}", "q": "{{absent}}"},
            {}, {"k1": "s3cret"})
        self.assertEqual(out["h"], "Bearer s3cret")
        self.assertEqual(out["q"], "")
        self.assertIn("absent", miss)

    def test_missing_secret_reported(self):
        out, miss = ext_tools.substitute("${secrets.nope}", {}, {})
        self.assertEqual(out, "")
        self.assertIn("secrets.nope", miss)


class TestValidateParams(unittest.TestCase):
    def setUp(self):
        self.spec, _ = ext_tools.parse_manifest(good_manifest())

    def test_required_missing(self):
        params, err = ext_tools.validate_params(self.spec, {})
        self.assertIsNone(params)
        self.assertIn("student_id", err)

    def test_coercion_and_extra_ignored(self):
        params, err = ext_tools.validate_params(
            self.spec, {"student_id": 123, "hack": "x"})
        self.assertIsNone(err)
        self.assertEqual(params, {"student_id": "123"})

    def test_non_dict(self):
        params, err = ext_tools.validate_params(self.spec, [1])
        self.assertIsNone(params)


class TestScriptRunner(unittest.TestCase):
    def test_script_echo(self):
        with tempfile.TemporaryDirectory() as d:
            script = os.path.join(d, "echo.py")
            with open(script, "w", encoding="utf-8") as f:
                f.write("import sys, json\n"
                        "d = json.load(sys.stdin)\n"
                        "print('hi ' + d['name'])\n")
            spec, _ = ext_tools.parse_manifest(good_manifest(
                exec={"type": "script", "script": "echo.py"}))
            out = ext_tools.run_script(spec, {"name": "小漓"}, d)
            self.assertEqual(out, "hi 小漓")

    def test_path_escape_rejected(self):
        spec, _ = ext_tools.parse_manifest(good_manifest(
            exec={"type": "script", "script": "../evil.py"}))
        self.assertIsNone(ext_tools.resolve_script_path(spec, "whatever"))

    def test_nonexistent_script(self):
        spec, _ = ext_tools.parse_manifest(good_manifest(
            exec={"type": "script", "script": "nope.py"}))
        out = ext_tools.run_script(spec, {}, tempfile.gettempdir())
        self.assertIn("执行失败", out)

    def test_nonzero_exit_reports_stderr(self):
        with tempfile.TemporaryDirectory() as d:
            script = os.path.join(d, "boom.py")
            with open(script, "w", encoding="utf-8") as f:
                f.write("import sys\nprint('坏了', file=sys.stderr)\nsys.exit(3)\n")
            spec, _ = ext_tools.parse_manifest(good_manifest(
                exec={"type": "script", "script": "boom.py"}))
            out = ext_tools.run_script(spec, {}, d)
            self.assertIn("退出码 3", out)
            self.assertIn("坏了", out)


class TestHttpRunner(unittest.TestCase):
    def test_file_url_get(self):
        """file:// 走 urllib FileHandler——端到端过 GET 与输出截断，零网络。"""
        with tempfile.TemporaryDirectory() as d:
            body = os.path.join(d, "data.txt")
            with open(body, "w", encoding="utf-8") as f:
                f.write("成绩: 98")
            url = "file:///" + body.replace("\\", "/").lstrip("/")
            spec, _ = ext_tools.parse_manifest(good_manifest(
                exec={"type": "http", "url": url, "query": {"sid": "{{student_id}}"}}))
            out = ext_tools.run_http(spec, {"student_id": "01"}, {})
            self.assertIn("成绩: 98", out)

    def test_missing_param_fails_before_request(self):
        spec, _ = ext_tools.parse_manifest(good_manifest(
            exec={"type": "http", "url": "https://x/{{missing}}"}))
        out = ext_tools.run_http(spec, {}, {})
        self.assertIn("缺少参数", out)

    def test_output_cap(self):
        with tempfile.TemporaryDirectory() as d:
            body = os.path.join(d, "big.txt")
            with open(body, "w", encoding="utf-8") as f:
                f.write("x" * 5000)
            url = "file:///" + body.replace("\\", "/").lstrip("/")
            spec, _ = ext_tools.parse_manifest(good_manifest(
                exec={"type": "http", "url": url, "output_cap": 200}))
            out = ext_tools.run_http(spec, {}, {})
            self.assertTrue(out.startswith("x" * 200))
            self.assertIn("已截断", out)

    def test_execute_never_raises(self):
        spec, _ = ext_tools.parse_manifest(good_manifest(
            exec={"type": "http", "url": "https://127.0.0.1:1/nope"}))
        out = ext_tools.execute(spec, {}, {}, tools_dir="x")
        self.assertTrue(isinstance(out, str))
        self.assertIn("执行失败", out)


class TestToolSchema(unittest.TestCase):
    def test_schema_shape(self):
        spec, _ = ext_tools.parse_manifest(good_manifest(
            params={"a": {"type": "string", "required": True},
                    "b": {"type": "number"}}))
        schema = ext_tools.tool_schema(spec)
        self.assertEqual(schema["type"], "function")
        self.assertEqual(schema["function"]["name"], "ext_query_grade")
        self.assertEqual(schema["function"]["parameters"]["required"], ["a"])
        self.assertEqual(schema["function"]["parameters"]["properties"]["b"]["type"],
                         "number")


class TestScriptEnv(unittest.TestCase):
    """打包态解释器解析 + 子进程中文编码。"""

    def test_non_frozen_uses_current_interpreter(self):
        self.assertEqual(ext_tools.script_interpreter(), [sys.executable])

    def test_frozen_never_falls_back_to_app_exe(self):
        with tempfile.TemporaryDirectory() as d:
            fake_exe = os.path.join(d, "小漓.exe")
            with open(fake_exe, "wb") as f:
                f.write(b"")
            with open(os.path.join(d, "x.py"), "w", encoding="utf-8") as f:
                f.write("print('hi')\n")
            env = {k: v for k, v in os.environ.items()
                   if k != "XIAOLI_EXT_PYTHON"}
            with mock.patch.object(ext_tools.sys, "frozen", True, create=True), \
                    mock.patch.object(ext_tools.sys, "executable", fake_exe), \
                    mock.patch.object(ext_tools.shutil, "which", return_value=None), \
                    mock.patch.dict(ext_tools.os.environ, env, clear=True):
                self.assertNotIn(fake_exe, ext_tools.script_interpreter() or [])
                self.assertIsNone(ext_tools.script_interpreter())
                spec, _ = ext_tools.parse_manifest(good_manifest(
                    exec={"type": "script", "script": "x.py"}))
                out = ext_tools.run_script(spec, {}, d)
                self.assertIn("未找到可用的 Python 解释器", out)

    def test_frozen_prefers_bundled_python(self):
        with tempfile.TemporaryDirectory() as d:
            fake_exe = os.path.join(d, "小漓.exe")
            bundled = os.path.join(d, "python.exe")
            for p in (fake_exe, bundled):
                with open(p, "wb") as f:
                    f.write(b"")
            env = {k: v for k, v in os.environ.items()
                   if k != "XIAOLI_EXT_PYTHON"}
            with mock.patch.object(ext_tools.sys, "frozen", True, create=True), \
                    mock.patch.object(ext_tools.sys, "executable", fake_exe), \
                    mock.patch.object(ext_tools.shutil, "which", return_value=None), \
                    mock.patch.dict(ext_tools.os.environ, env, clear=True):
                self.assertEqual(ext_tools.script_interpreter(), [bundled])

    def test_chinese_stdout_and_stderr_utf8(self):
        with tempfile.TemporaryDirectory() as d:
            good = os.path.join(d, "good.py")
            with open(good, "w", encoding="utf-8") as f:
                f.write("import sys, json\n"
                        "d = json.load(sys.stdin)\n"
                        "print('结果:' + d['name'])\n")
            spec, _ = ext_tools.parse_manifest(good_manifest(
                exec={"type": "script", "script": "good.py"}))
            self.assertEqual(ext_tools.run_script(spec, {"name": "小漓"}, d),
                             "结果:小漓")
            boom = os.path.join(d, "boom.py")
            with open(boom, "w", encoding="utf-8") as f:
                f.write("import sys\nprint('警告行', file=sys.stderr)\n"
                        "sys.exit(2)\n")
            spec, _ = ext_tools.parse_manifest(good_manifest(
                exec={"type": "script", "script": "boom.py"}))
            out = ext_tools.run_script(spec, {}, d)
            self.assertIn("退出码 2", out)
            self.assertIn("警告行", out)


if __name__ == "__main__":
    unittest.main()
