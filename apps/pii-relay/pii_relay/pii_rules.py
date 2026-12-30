"""PII 専用中継で REST と Responses WebSocket に共通の検出・保持条件。"""
import json


API_VERSION = "2026-05-01"
MODEL_VERSION = "2026-05-01"

# 検出は Language の既定条件で行い、保持する範囲は応答のカテゴリと詳細分類で決める。
PARAMETERS = {
    "loggingOptOut": True,
    "modelVersion": MODEL_VERSION,
    "stringIndexType": "Utf16CodeUnit",
}

# REST の PiiCategory と、応答だけに現れる親カテゴリを区別する。
PRESERVED = frozenset({
    "Person", "Organization", "JPMyNumberCorporate", "Age", "Date", "DateOfBirth",
    "ExpirationDate", "IPAddress", "City", "State", "GPE", "Location", "Airport",
    "URL", "SWIFTCode", "ABARoutingNumber", "SortCode",
})
PRESERVED_CATEGORIES = PRESERVED | {"PersonType", "DateTime", "Quantity"}
NUMERIC_TYPES = ("Age", "Quantity", "Number")


def is_preserved(entity):
    """Numeric は一般の数量・年齢だけを保持し、番号や未知の詳細分類は伏せる。"""
    category = entity.get("category")
    return isinstance(category, str) and (
        category in PRESERVED_CATEGORIES
        or (category == "Numeric" and entity.get("type") in NUMERIC_TYPES)
    )


# 検出・分割・保持条件が異なる以前の検査記録は再利用しない。
POLICY = json.dumps(
    ["text-pii-v2", API_VERSION, PARAMETERS, "utf16-4800-256", sorted(PRESERVED_CATEGORIES), NUMERIC_TYPES],
    sort_keys=True, separators=(",", ":"),
)
