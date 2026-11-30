import "server-only";

import { ManagedIdentityCredential } from "@azure/identity";

const tokenExchangeScope = "api://AzureADTokenExchange/.default";

/**
 * Portal専用の実行IDから、Entraがアプリ自身の認証に使うアサーションを取得します。
 * @param identityClientId - Portal用のユーザー割り当てマネージドIDを選択するClient ID。
 * @param credential - Azureの実行IDトークンを取得する依存。試験時は置き換えられます。
 */
export function createClientAssertion(identityClientId: string,
  credential: Pick<ManagedIdentityCredential, "getToken"> = new ManagedIdentityCredential({ clientId: identityClientId })): () => Promise<string> {
  return async () => {
    try {
      const assertion = await credential.getToken(tokenExchangeScope, { abortSignal: AbortSignal.timeout(8_000) });
      if (assertion?.token) return assertion.token;
    } catch {
      // Azure SDKの例外に含まれる環境情報を認証ログへ渡しません。
    }
    throw new Error("Portal federated client assertion unavailable");
  };
}
