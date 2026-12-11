"""I21 机检自身的用例 —— 证明它抓得到问题，不是一条永远绿的装饰。

守的失效模式：CC 侧与 Codex 侧共用同一个信道 reader。后果是一侧读完消息推进水位，
**另一侧的徽章一起消失**，发给它的消息永远不会被提示，而两侧各自的测试全都照常通过。

这里既测"该红时真红"，也测真实仓库当前状态确实通过——只测前者会漏掉机检写错路径
（永远读不到东西自然永远不相交），只测后者则无法证明它有判别力。
"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent.parent
SCRIPT = ROOT / "scripts" / "check_reader_identity.py"


def _load():
    spec = importlib.util.spec_from_file_location("_i21_under_test", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


check = _load()


class TestEvaluate:
    def test_distinct_readers_pass(self):
        assert check.evaluate({"leader-cc"}, {"leader-codex"}) == []

    def test_shared_reader_is_caught(self):
        """核心断言：两侧同名必须变红。"""
        errors = check.evaluate({"leader-cc"}, {"leader-cc"})
        assert len(errors) == 1
        assert "共用 reader" in errors[0]

    def test_partial_overlap_is_caught(self):
        errors = check.evaluate({"leader-cc"}, {"leader-codex", "leader-cc"})
        # 既报共用，也报同侧多身份
        assert any("共用 reader" in e for e in errors)

    def test_empty_reader_is_caught(self):
        """空 reader 会让 hook 静默退出——装了等于没装，必须报。"""
        errors = check.evaluate({""}, {"leader-codex"})
        assert any("空的 reader" in e for e in errors)

    def test_multiple_readers_on_one_side_is_caught(self):
        errors = check.evaluate({"leader-cc", "leader-cc-2"}, {"leader-codex"})
        assert any("个不同 reader" in e for e in errors)

    @pytest.mark.parametrize("bad", ["leader cc", "leader/cc", "leader:cc", "a" * 101])
    def test_malformed_reader_is_caught(self, bad):
        errors = check.evaluate({bad}, {"leader-codex"})
        assert any("不是合法角色标识" in e for e in errors)

    def test_one_side_absent_is_not_a_violation(self):
        """适配器分批交付是既定节奏，缺席不算违规。"""
        assert check.evaluate({"leader-cc"}, set()) == []
        assert check.evaluate(set(), {"leader-codex"}) == []
        assert check.evaluate(set(), set()) == []


class TestSharedNames:
    """共享名表（channel_identity.SHARED_NAMES）与两侧注册面写死的 reader 必须一致。

    未读提示与身份声明都按这张表认共享名：注册面换了名字而表没跟上，新名字会被当成
    普通名字（谁都能声明它），旧名字的点名会对已声明会话只报数，却再没有会话按它取数。
    """

    TABLE = {"leader-cc": "cc", "leader-codex": "codex"}

    def test_matching_table_passes(self):
        assert check.evaluate_shared({"leader-cc"}, {"leader-codex"}, self.TABLE) == []

    def test_a_reader_missing_from_the_table_is_caught(self):
        errors = check.evaluate_shared({"leader-claude"}, {"leader-codex"}, self.TABLE)
        assert any("leader-claude" in e and "共享名表" in e for e in errors)

    def test_a_table_name_no_side_registers_is_caught(self):
        errors = check.evaluate_shared({"leader-cc"}, {"leader-codex"}, {**self.TABLE, "leader-x": "codex"})
        assert any("leader-x" in e for e in errors)

    def test_a_name_on_the_wrong_host_is_caught(self):
        errors = check.evaluate_shared({"leader-cc"}, {"leader-codex"}, {"leader-cc": "codex", "leader-codex": "cc"})
        # Each side: its reader is not the table's name for it, and the table's name for it is not registered.
        assert len(errors) == 4

    def test_an_absent_side_compares_nothing(self):
        assert check.evaluate_shared({"leader-cc"}, set(), self.TABLE) == []

    def test_an_unreadable_table_is_caught(self, tmp_path):
        source = tmp_path / "channel_identity.py"
        source.write_text("SHARED_NAMES = dict(cc='leader-cc')\n", encoding="utf-8")
        errors: list[str] = []
        assert check._shared_names(errors, source) == {}
        assert errors and "SHARED_NAMES" in errors[0]


class TestAgainstRealRepo:
    def test_cc_side_actually_registers_a_reader(self):
        """防机检写错路径：若 CC 侧读出空集，上面的"不相交"就成了空洞的真。"""
        errors: list[str] = []
        cc = check._cc_readers(errors)
        assert errors == []
        assert cc == {"leader-cc"}, f"CC 侧 reader 实测为 {cc}"

    def test_the_shared_name_table_is_read_from_the_identity_rules(self):
        errors: list[str] = []
        assert check._shared_names(errors) == {"leader-cc": "cc", "leader-codex": "codex"}
        assert errors == []

    def test_declaring_a_registered_reader_or_a_task_mention_is_refused(self):
        """声明名的校验拒收两侧注册面真实写死的 reader 与 task- 前缀（注册面改名而校验没跟上就红）。"""
        from aiteam.api.channel_identity import name_problem

        errors: list[str] = []
        registered = check._cc_readers(errors) | check._codex_readers(errors)
        assert errors == [] and len(registered) == 2
        for reader in registered:
            assert name_problem(reader) == "shared_name", reader
            assert name_problem(reader.upper()) == "shared_name", reader
        assert name_problem("task-0897e062") == "task_prefix"
        assert name_problem("Task-review") == "task_prefix"

    def test_real_repo_passes(self):
        assert check.main() == 0
