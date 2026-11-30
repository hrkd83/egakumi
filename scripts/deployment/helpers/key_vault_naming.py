"""配備済みKey Vaultの名前とデータプレーンURLを導出する。"""


def application_vault_origin(stem):
    """選択した環境に対応するアプリ用Vaultの起点を返す。"""
    vault_name = f'kv-{stem}'
    return f'https://{vault_name}.vault.azure.net'


def public_tls_vault_name(stem):
    """選択した環境に対応する公開TLS用Vault名を返す。"""
    return f'kv-{stem}-tls'
