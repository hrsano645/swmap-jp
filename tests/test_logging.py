"""
イベント更新スクリプトのログ出力テスト
（ネットワーク・Google Sheets・ブラウザには接続しない）
"""

import ast
import logging
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

import update_sw_eventlist
from sw_event_collectors.doorkeeper_collector import DoorkeeperCollector
from sw_event_collectors.event_processor import EventProcessor

PROJECT_ROOT = Path(update_sw_eventlist.__file__).parent
LOGGER_NAMES = ["update_sw_eventlist", "sw_event_collectors"]
API_KEY = "dummy-secret-key"


def make_event(name, date="2025-07-01T10:00:00+09:00"):
    """架空のイベントデータを作成"""
    return {"イベント名": name, "開催日": date}


@contextmanager
def unconfigured_logging():
    """pytestのハンドラーを一時的に外し、コマンドライン実行時と同じ未設定状態にする"""
    root = logging.getLogger()
    handlers, level = root.handlers[:], root.level
    levels = {name: logging.getLogger(name).level for name in LOGGER_NAMES}
    root.handlers[:] = []
    try:
        yield
    finally:
        root.handlers[:] = handlers
        root.setLevel(level)
        for name, original in levels.items():
            logging.getLogger(name).setLevel(original)


@pytest.fixture
def run_main(monkeypatch, capsys):
    """収集・保存処理を差し替えてmain()を実行し、出力と保存結果を返す"""

    def run(doorkeeper=(), peatix=(), error=None):
        saved = []

        def collect_doorkeeper():
            if error:
                raise error
            return list(doorkeeper)

        def fake_init(self):
            self.doorkeeper_collector = SimpleNamespace(
                collect_events=collect_doorkeeper
            )
            self.peatix_collector = SimpleNamespace(
                collect_events=lambda: list(peatix)
            )
            self.event_processor = EventProcessor()
            self.storage = SimpleNamespace(save_events=saved.append)

        monkeypatch.setattr(
            update_sw_eventlist.StartupWeekendEventCollector, "__init__", fake_init
        )
        with unconfigured_logging():
            update_sw_eventlist.main()
        return capsys.readouterr(), saved

    return run


def make_doorkeeper_collector(api_key=API_KEY):
    """架空の設定でDoorkeeperCollectorを作成"""
    return DoorkeeperCollector(
        SimpleNamespace(
            doorkeeper_api_key=api_key,
            has_doorkeeper_api_key=True,
            startup_weekend_keywords=["startup weekend"],
        )
    )


def test_no_print_calls_remain():
    """更新スクリプトにprintが残っていないこと"""
    files = [
        PROJECT_ROOT / "update_sw_eventlist.py",
        *sorted((PROJECT_ROOT / "sw_event_collectors").glob("*.py")),
    ]
    for file in files:
        for node in ast.walk(ast.parse(file.read_text(encoding="utf-8"))):
            is_print = isinstance(node, ast.Name) and node.id == "print"
            assert not is_print, f"{file.name}:{node.lineno}"


def test_successful_run_shows_progress_once(run_main):
    """正常終了時、進捗が標準出力に重複なく表示されること"""
    tokyo = make_event("Startup Weekend Tokyo")
    osaka = make_event("Startup Weekend Osaka", "2025-07-08T10:00:00+09:00")

    output, saved = run_main(doorkeeper=[tokyo], peatix=[osaka])

    assert saved == [[osaka, tokyo]]
    assert output.err == ""
    for message in [
        "[INFO] 🚀 Startup Weekend イベント収集を開始します",
        "[INFO] 🔄 イベントデータをマージ中...",
        "[INFO] ✅ マージ完了: 合計 2 件のイベント",
        "[INFO] 🏁 イベント収集が完了しました",
    ]:
        assert output.out.count(message) == 1


def test_empty_run_logs_warning(run_main):
    """イベントが0件の場合、警告を出して保存しないこと"""
    output, saved = run_main()

    assert saved == []
    assert output.out.count("[WARNING] ⚠️ 収集できたイベントがありません") == 1


def test_exception_is_visible(run_main):
    """例外発生時、エラーが表示されること"""
    output, saved = run_main(error=RuntimeError("テスト用エラー"))

    assert saved == []
    message = "[ERROR] ❌ プログラム実行中にエラーが発生しました: テスト用エラー"
    assert output.out.count(message) == 1


def test_configure_logging_twice_does_not_duplicate(capsys):
    """設定を複数回呼んでもログが重複しないこと"""
    with unconfigured_logging():
        update_sw_eventlist.configure_logging()
        update_sw_eventlist.configure_logging()
        logging.getLogger("sw_event_collectors.utils").info("一度だけ")

    assert capsys.readouterr().out.count("一度だけ") == 1


def test_third_party_info_logs_are_hidden(capsys):
    """外部ライブラリのINFOは表示せず、WARNING以上は表示すること"""
    with unconfigured_logging():
        update_sw_eventlist.configure_logging()
        logging.getLogger("httpx").info("外部INFO")
        logging.getLogger("httpx").warning("外部WARNING")

    out = capsys.readouterr().out
    assert "外部INFO" not in out
    assert "外部WARNING" in out


def test_doorkeeper_http_error_is_logged_without_api_key(monkeypatch, caplog):
    """HTTPエラーをトレースバック付きで1件だけ記録し、APIキーを含めないこと"""

    def fake_get(url, params, headers):
        request = httpx.Request("GET", url, params=params, headers=headers)
        return httpx.Response(401, request=request)

    monkeypatch.setattr(httpx, "get", fake_get)

    with caplog.at_level(logging.INFO, logger="sw_event_collectors"):
        assert make_doorkeeper_collector().collect_events() == []

    errors = [r for r in caplog.records if r.levelno >= logging.ERROR]
    assert len(errors) == 1
    assert errors[0].exc_info
    assert "401" in caplog.text
    assert API_KEY not in caplog.text


def test_invalid_api_key_header_does_not_leak_key(monkeypatch, caplog):
    """不正なヘッダー値を含む例外が発生しても、APIキーをログに出さないこと"""

    def fake_get(url, params, headers):
        # httpx（h11）は不正なヘッダー値をそのまま例外メッセージに含める
        value = headers["Authorization"].encode()
        raise httpx.LocalProtocolError(f"Illegal header value {value!r}")

    monkeypatch.setattr(httpx, "get", fake_get)

    with caplog.at_level(logging.INFO, logger="sw_event_collectors"):
        assert make_doorkeeper_collector(f"{API_KEY} ").collect_events() == []

    assert [r.levelno for r in caplog.records].count(logging.ERROR) == 1
    assert "DOORKEEPER_API_KEY" in caplog.text
    assert API_KEY not in caplog.text
