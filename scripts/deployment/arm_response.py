"""基盤の配備で使うARM応答の状態、リージョンと一覧の継続先を照合する。"""

from urllib.parse import parse_qs, urlsplit


class DeploymentError(RuntimeError):
    """構築の停止理由を、秘密値を含めず呼出元へ返す例外。"""
    pass


def same_azure_location(actual: str, expected: str) -> bool:
    """ARMの表示名（Japan East）と設定コード（japaneast）を照合する。

    APIによって同じリージョンが空白付きで返るため、ASCII空白と大小文字だけを
    正規化する。別リージョン・記号の違いは一致にせず、所有IDやタグの検査も維持する。
    """
    if not isinstance(actual, str) or not isinstance(expected, str):
        return False
    return actual.replace(" ", "").casefold() == expected.replace(" ", "").casefold()


def require_success(response: dict, operation: str, allowed=(200, 201, 204)) -> dict:
    """許可したHTTP状態か確認し、エラー本文を表示せず構造化したbodyを返す。"""
    if response["statusCode"] not in allowed:
        raise DeploymentError(f"{operation} failed (HTTP {response['statusCode']})")
    return response.get("body") or {}


def collection_page(value: str, collection_id: str, api_version: str, *, unfiltered: bool = False) -> str:
    """継続URLを同じARMホスト・同じ子一覧・同じAPI版に限定する。"""
    if (not isinstance(value, str) or not value
        or any(ord(character) < 32 or ord(character) == 127 for character in value)):
        raise ValueError()
    parsed = urlsplit(value)
    query = parse_qs(parsed.query, keep_blank_values=True, strict_parsing=True)
    paging = {"api-version", "$skip", "$top", "$skiptoken", "$skipToken"}
    if (parsed.fragment or parsed.username or parsed.password or parsed.port not in (None, 443)
        or parsed.scheme not in ("", "https")
        or parsed.netloc and parsed.hostname != "management.azure.com"
        or parsed.scheme and not parsed.netloc
        or parsed.path.casefold() != collection_id.casefold()
        or query.get("api-version") != [api_version]
        or unfiltered and (set(query) - paging
                           or any(len(values) != 1 for values in query.values()))):
        # 一覧からの消失を証明するとき、継続先へfilter等が追加されて対象が
        # 除外されないようにする。ページ送り用の値だけを引き継ぐ。
        raise ValueError()
    return parsed.path + "?" + parsed.query
