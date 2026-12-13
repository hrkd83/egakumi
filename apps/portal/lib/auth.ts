import "server-only";
import { betterAuth } from "better-auth";
import { getAuthDatabase } from "@/lib/auth-database";
import { getAuthEnvironment } from "@/lib/auth-environment";
import { createPortalAuthOptions } from "@/lib/auth-options";
import { apiAuthenticationEnabled, readApiAuthenticationSettings } from "@/lib/api-auth/settings";
import { getPortalApiAuthentication } from "@/lib/api-auth/service";
import type { PortalInitialApiAuthentication } from "@/lib/auth-initial-api";

/** 構成の読み込みをリクエスト時まで遅らせる、サーバー専用の認証インスタンスです。 */
let auth: ReturnType<typeof initializeAuth> | undefined;

/** 定義したオプションの型を維持したままBetter Authを生成します。 */
function initializeAuth() {
  return betterAuth(createPortalAuthOptions(getAuthEnvironment(), getAuthDatabase(), undefined, getInitialApiAuthentication()));
}

/** API試用の構成を検証し、初回認証に使える場合だけPortalのログインへ組み込みます。 */
function getInitialApiAuthentication(): PortalInitialApiAuthentication | undefined {
  if (!apiAuthenticationEnabled()) return undefined;
  try {
    const { scope } = readApiAuthenticationSettings();
    return { scope, connect: (session, grant) => getPortalApiAuthentication().connectInitialSession(session, grant) };
  } catch {
    console.warn("[portal-auth] initial-api-authorization-settings-unavailable");
  }
}

/**
 * サーバー内部で共有する認証処理を、最初のリクエストで初期化します。
 * @returns SQLを使用するBetter AuthのAPIとリクエストハンドラー。
 */
export function getAuth() {
  auth ??= initializeAuth();
  return auth;
}
