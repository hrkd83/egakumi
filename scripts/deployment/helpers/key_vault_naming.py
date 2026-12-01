"""配備済みKey Vaultの名前とデータプレーンURLを導出する。"""


def application_vault_name(stem: str) -> str:
    """アプリ用 Vault の名前を返す。"""
    return f"kv-{stem}-app"


def application_vault_origin(stem: str) -> str:
    """選択した環境に対応するアプリ用Vaultの起点を返す。"""
    return f"https://{application_vault_name(stem)}.vault.azure.net"


def apim_vault_name(stem: str) -> str:
    """APIM の Named Value 用 Vault の名前を返す。"""
    return f"kv-{stem}-api"


def public_tls_vault_name(stem: str) -> str:
    """選択した環境に対応する公開TLS用Vault名を返す。"""
    return f"kv-{stem}-tls"


def root_ca_vault_name(stem: str) -> str:
    """Firewall のルート CA 署名用 Vault の名前を返す。"""
    return f"kv-{stem}-rca"


def intermediate_ca_vault_name(stem: str) -> str:
    """Firewall の中間 CA 用 Vault の名前を返す。"""
    return f"kv-{stem}-ica"
