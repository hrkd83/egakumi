import { getAuthEnvironment } from "@/lib/auth-environment";
import { readPortalPrincipal } from "@/lib/auth-session";
import { handleDocumentAnalysis } from "@/lib/document-analysis-gateway";

/** Portalで本人を確認し、選択された認証方式でGatewayの文書解析APIを実行します。 */
export async function POST(request: Request): Promise<Response> {
  return handleDocumentAnalysis(request, { readSession: readPortalPrincipal, readPortalOrigin: () => getAuthEnvironment().baseURL });
}
