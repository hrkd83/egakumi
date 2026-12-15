import { getAuthEnvironment } from "@/lib/auth-environment";
import { readPortalPrincipal } from "@/lib/auth-session";
import { handleSubscriptionTest } from "@/lib/api-auth/subscription-test";

/** サインイン中の利用者が入力した購読キーで、選択したGateway APIの接続を試します。 */
export async function POST(request: Request): Promise<Response> {
  return handleSubscriptionTest(request, {
    readPortalOrigin: () => getAuthEnvironment().baseURL,
    signedIn: async () => Boolean(await readPortalPrincipal()),
  });
}
