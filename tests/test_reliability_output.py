"""Python-вывод внешнего анализатора не смешивается с JSON конвейера."""

import json
import subprocess
import sys

import pytest


@pytest.mark.parametrize("outcome, expected_code", [
    ("success", None),
    ("permanent", "adapter_error"),
    ("transient", "dependency_unavailable"),
    ("load_error", "dependency_unavailable"),
])
def test_plugin_output_and_exception_text_are_discarded(outcome, expected_code):
    """Вход: результат шумного плагина. Выход: чистый JSON и сохранённый тип ошибки.

    Отдельный интерпретатор оставляет стандартную обработку warnings, без
    перехвата предупреждений самим pytest. Канал заменён простым накопителем.
    """
    source = '''
import json
import sys
from types import SimpleNamespace
import warnings
from school_lab import reliability_adapter as adapter

outcome = sys.argv[1]
warnings.simplefilter("always")

def noisy_output(stage):
    print("PRIVATE-STDOUT-" + stage)
    print("PRIVATE-STDERR-" + stage, file=sys.stderr)
    warnings.warn("PRIVATE-WARNING-" + stage, UserWarning)

def load_plugin(*, plugins):
    assert plugins is True
    noisy_output("import")
    if outcome == "load_error":
        raise ConnectionError("PRIVATE-EXCEPTION-import")
    analyzer = SimpleNamespace(analyzer_version="1.7")
    return SimpleNamespace(registry=SimpleNamespace(create=lambda name: analyzer))

def analyze(*args):
    noisy_output("analyze")
    if outcome == "permanent":
        raise RuntimeError("PRIVATE-EXCEPTION-analyze")
    if outcome == "transient":
        raise ConnectionError("PRIVATE-EXCEPTION-analyze")
    return {"checked": True}

class Sender:
    def __init__(self):
        self.messages = []
        self.closed = False
    def send(self, value):
        self.messages.append(value)
    def close(self):
        self.closed = True

adapter.build_application = load_plugin
adapter.analyze_sync = analyze
sender = Sender()
submission = SimpleNamespace(submission_id="output-check", code="value = 1\\n")
adapter._reliable_process_entry(sender, submission, "noisy", None,
                                SimpleNamespace(plugins=True))
print(json.dumps({"messages": sender.messages, "closed": sender.closed}))
'''
    completed = subprocess.run(
        [sys.executable, "-B", "-X", "utf8", "-c", source, outcome],
        capture_output=True, text=True, encoding="utf-8", timeout=15, check=True,
    )
    assert completed.stderr == ""
    assert "PRIVATE-" not in completed.stdout
    result = json.loads(completed.stdout)
    assert result["closed"] is True
    if outcome == "load_error":
        assert result["messages"] == [["error", {
            "code": expected_code, "analyzer_version": "unknown",
        }]]
    else:
        assert result["messages"][0] == ["started", {
            "submission_id": "output-check", "analyzer_id": "noisy", "analyzer_version": "1.7",
        }]
        if expected_code is None:
            assert result["messages"][1] == ["result", {"checked": True}]
        else:
            assert result["messages"][1] == ["error", {
                "code": expected_code, "analyzer_version": "1.7",
            }]
