"""共用の非公開コンテナーレジストリの名前を導出する。"""


def registry_name(stem: str) -> str:
    """最短の環境名と製品名でも ACR の最小長を満たす共通名を返す。"""
    return "cr" + stem.replace("-", "") + "app"
