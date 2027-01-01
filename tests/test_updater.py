"""软件内自动更新引擎单元测试。"""
import hashlib
from types import SimpleNamespace

import pytest

from lib import updater


def test_version_parsing_and_comparison():
    assert updater.parse_version("v2.3.2") == (2, 3, 2)
    assert updater.parse_version("2.4.0-beta.1") == (2, 4, 0)
    assert updater.is_newer_version("v2.3.3", "2.3.2") is True
    assert updater.is_newer_version("2.4", "2.3.9") is True
    assert updater.is_newer_version("2.3.2", "2.3.2") is False
    assert updater.is_newer_version("2.3.1", "2.3.2") is False


def test_current_asset_suffix_mapping():
    assert updater.current_asset_suffix("darwin", "arm64") == "_macOS_arm64.dmg"
    assert updater.current_asset_suffix("darwin", "x86_64") == "_macOS_x86_64.dmg"
    assert updater.current_asset_suffix("win32", "AMD64") == "_windows_x64.zip"
    assert updater.current_asset_suffix("linux", "x86_64") is None


def test_parse_and_verify_sha256(tmp_path):
    sample = tmp_path / "JAV_SCRAPER_v2.4.0_macOS_arm64.dmg"
    payload = b"fake-dmg-binary-payload-123456"
    sample.write_bytes(payload)
    digest = hashlib.sha256(payload).hexdigest()

    sums_text = (
        f"{digest}  JAV_SCRAPER_v2.4.0_macOS_arm64.dmg\n"
        f"{'0' * 64}  JAV_SCRAPER_v2.4.0_windows_x64.zip\n"
    )
    parsed = updater.parse_sha256sums(sums_text)
    assert parsed["JAV_SCRAPER_v2.4.0_macOS_arm64.dmg"] == digest
    assert updater.verify_file_sha256(str(sample), digest) is True
    assert updater.verify_file_sha256(str(sample), "f" * 64) is False


def test_fetch_latest_release_matches_platform_asset(monkeypatch):
    fake_json = {
        "tag_name": "v2.4.0",
        "name": "v2.4.0",
        "body": "修复若干问题",
        "html_url": "https://github.com/sangokvip/JAV-Scraper/releases/tag/v2.4.0",
        "assets": [
            {
                "name": "JAV_SCRAPER_v2.4.0_macOS_arm64.dmg",
                "browser_download_url": "https://example.com/arm64.dmg",
                "size": 104857600,
            },
            {
                "name": "SHA256SUMS.txt",
                "browser_download_url": "https://example.com/SHA256SUMS.txt",
                "size": 256,
            },
        ],
    }

    class _Resp:
        def raise_for_status(self):
            pass

        def json(self):
            return fake_json

    monkeypatch.setattr(updater, "current_asset_suffix", lambda *a, **kw: "_macOS_arm64.dmg")
    monkeypatch.setattr(updater.requests, "get", lambda *a, **kw: _Resp())
    info = updater.fetch_latest_release()
    assert info["version"] == "2.4.0"
    assert info["asset_name"] == "JAV_SCRAPER_v2.4.0_macOS_arm64.dmg"
    assert info["download_url"] == "https://example.com/arm64.dmg"
    assert info["checksums_url"] == "https://example.com/SHA256SUMS.txt"


def test_download_file_progress_and_cancel_cleanup(tmp_path, monkeypatch):
    chunks = [b"aaa", b"bbb", b"ccc"]

    class _StreamResp:
        headers = {"Content-Length": "9"}

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def raise_for_status(self):
            pass

        def iter_content(self, chunk_size=1024):
            for c in chunks:
                yield c

    monkeypatch.setattr(updater.requests, "get", lambda *a, **kw: _StreamResp())

    dest = tmp_path / "pkg.dmg"
    seen = []
    updater.download_file("https://example.com/pkg.dmg", str(dest), progress_cb=lambda d, t: seen.append((d, t)))
    assert dest.read_bytes() == b"aaabbbccc"
    assert seen[-1] == (9, 9)

    dest_cancel = tmp_path / "cancel.dmg"
    with pytest.raises(InterruptedError):
        updater.download_file("https://example.com/pkg.dmg", str(dest_cancel), cancel_check=lambda: True)
    assert not dest_cancel.exists()
    assert not (tmp_path / "cancel.dmg.part").exists()
