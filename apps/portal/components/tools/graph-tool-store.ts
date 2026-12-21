import { createStore } from "zustand/vanilla";
import type { GraphToolComplete, GraphToolFailure, GraphToolResult } from "../../lib/graph-tool-contracts.ts";
import type { SubscriptionTestConnection } from "../../lib/api-auth/subscription-test-contract.ts";
import type { useTryAuthentication } from "../try-authentication";

type TrialSelection = Pick<ReturnType<typeof useTryAuthentication>["selection"], "authentication" | "revision" | "status">;

/** 認証方式・キーの変更と接続失効で結果を消去し、Entra の更新中は進行中の要求を維持します。 */
export function shouldResetGraphTrial(current: TrialSelection, previous: TrialSelection): boolean {
  if (current.revision !== previous.revision || current.authentication !== previous.authentication) return true;
  if (current.authentication === "subscription") return false;
  return (previous.status === "connected" || previous.status === "busy") &&
    current.status !== "connected" && current.status !== "busy";
}

/** 秘密を保持しない、Graph確認パネルの表示状態です。 */
export type GraphToolViewState = {
  phase: "idle" | "running" | "complete" | "error" | "sign_in_required" | "pending";
  connection: SubscriptionTestConnection | null;
  flowId: string | null;
  result: GraphToolComplete | null;
  failure: GraphToolFailure | null;
  language: "curl" | "nextjs" | "fastapi" | "php" | "dify";
};

type GraphToolActions = {
  reset: () => void;
  begin: () => void;
  receive: (result: GraphToolResult) => void;
  fail: (failure: GraphToolFailure) => void;
  setLanguage: (language: GraphToolViewState["language"]) => void;
};

/** Graph試用の結果をパネル内に保持し、接続を解除すると表示から消します。 */
export function createGraphToolStore() {
  return createStore<GraphToolViewState & GraphToolActions>((set) => ({
    phase: "idle", result: null, failure: null, language: "curl", connection: null, flowId: null,
    reset: () => set({ phase: "idle", result: null, failure: null, connection: null, flowId: null }),
    begin: () => set({ phase: "running", result: null, failure: null }),
    receive: (result) => {
      if (result.status === "sign_in_required") set({ phase: result.status, connection: result.connection, flowId: result.connection.flowId });
      else if (result.status === "pending") set({ phase: result.status });
      else set({ phase: "complete", result, failure: null, connection: null });
    },
    fail: (failure) => {
      const clear = ["ConnectionIdentityMismatch", "GraphConnectionExpired", "SubscriptionRejected", "AuthenticationRequired"].includes(failure.error.code);
      set({ phase: "error", result: null, failure,
        ...(clear || failure.connectionReady ? { connection: null } : {}), ...(clear ? { flowId: null } : {}) });
    },
    setLanguage: (language) => set({ language }),
  }));
}
