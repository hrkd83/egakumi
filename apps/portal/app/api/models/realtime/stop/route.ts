import { getAuthEnvironment } from "@/lib/auth-environment";
import { readPortalPrincipal } from "@/lib/auth-session";
import { handleRealtimeStop } from "@/lib/realtime-webrtc";

/** 本人のセッションと開始時の認証方式に束縛された通話だけを停止します。 */
export async function POST(request: Request): Promise<Response> {
  return handleRealtimeStop(request, { readSession: readPortalPrincipal, readPortalOrigin: () => getAuthEnvironment().baseURL });
}
