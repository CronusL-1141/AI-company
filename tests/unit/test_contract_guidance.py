"""Refusals point to what each side can establish about the outdated installation."""

import pytest

from aiteam.api.contract import refusal
from aiteam.types import RuntimeSource


@pytest.mark.parametrize(("kind", "label"), [
    ("desktop", "桌面版"),
    ("package", "Python 包"),
    ("unknown-test-kind", "来源类型未知"),
])
def test_service_refusal_names_its_confirmed_provider_and_limits_repairs_to_that_provider(kind, label):
    provider = RuntimeSource(kind=kind, code_root="/fixture/service package", python="/fixture/python")
    denied = refusal("999", None, service_version="1.2.3", provider=provider)
    assert denied.update == "service"
    assert "1.2.3" in denied.detail and provider.code_root in denied.detail and label in denied.detail
    if kind == "desktop":
        assert "桌面应用" in denied.detail
    assert "install.py" not in denied.detail and "codex_adapter.py" not in denied.detail
    assert "plugin update" not in denied.detail
    assert "pip install -e" not in denied.detail


def test_refusal_without_an_installation_reports_the_service_version_and_does_not_infer_a_channel():
    denied = refusal("999", None, service_version="1.2.3")
    assert "1.2.3" in denied.detail and "来源未知" in denied.detail
    assert "pip install" not in denied.detail and "plugin update" not in denied.detail
