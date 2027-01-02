"""合成テスト用の保護ファイルと、Windows でも利用できる実リンクを作成する。"""
from contextlib import contextmanager
import os
import subprocess
from unittest import mock

from deployment.helpers.powershell_runtime import locate_powershell
from deployment.helpers.private_permissions import protect_new_path


def write_private(path, text):
    """空のテストファイルだけを保護してから合成値を書き込む。"""
    path.touch(exist_ok=False)
    protect_new_path(path)
    path.write_text(text, encoding="utf-8")


def isolated_environment():
    """Windowsでは実際のACL検査に必要なPowerShellだけを明示して環境を隔離する。"""
    values = {}
    if os.name == "nt":
        values.update(WORKFORCE_PWSH=locate_powershell(), SystemRoot=os.environ["SystemRoot"])
    return mock.patch.dict(os.environ, values, clear=True)


@contextmanager
def directory_link(link, target):
    """Windowsでシンボリックリンクの特権がない場合も実際の再解析ポイントで検査する。"""
    try:
        link.symlink_to(target, target_is_directory=True)
    except OSError as error:
        if os.name != "nt" or error.winerror != 1314:
            raise
        env = dict(os.environ, EGAKUMI_TEST_LINK=str(link), EGAKUMI_TEST_TARGET=str(target))
        result = subprocess.run(
            [locate_powershell(), "-NoProfile", "-NonInteractive", "-Command",
             "New-Item -ItemType Junction -Path $env:EGAKUMI_TEST_LINK "
             "-Value $env:EGAKUMI_TEST_TARGET -ErrorAction Stop | Out-Null"],
            env=env, capture_output=True, timeout=20, creationflags=subprocess.CREATE_NO_WINDOW,
        )
        if result.returncode:
            raise AssertionError("Synthetic junction creation failed")
        remove = link.rmdir
    else:
        remove = link.unlink
    try:
        yield link
    finally:
        remove()


@contextmanager
def file_link(link, target):
    """ファイルへのリンクを用意する。作成権限がなければ親のジャンクション経由で参照する。"""
    try:
        link.symlink_to(target)
    except OSError as error:
        if os.name != "nt" or error.winerror != 1314:
            raise
        with directory_link(link, target.parent):
            yield link / target.name
    else:
        try:
            yield link
        finally:
            link.unlink()
