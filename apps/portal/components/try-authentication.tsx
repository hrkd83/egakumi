"use client";

import { useEffect, useState } from "react";
import { useStore } from "zustand";
import { createStore } from "zustand/vanilla";
import { z } from "zod";
import { CircleCheck, LoaderCircle, ShieldCheck } from "lucide-react";
import { Button } from "@/components/ui/button";
import { SubscriptionTestButton } from "@/components/subscription-connection-test";
import type { SubscriptionTestTarget } from "@/lib/api-auth/subscription-test-contract";
import { startPortalApiAuthorization } from "@/lib/api-auth/browser";
import type { TryCredential } from "@/lib/api-auth/try-credential";
import type { Locale } from "@/lib/i18n/config";

const statusResponse = z.object({ status: z.enum(["disconnected", "connected", "busy", "reauthentication_required"]) });
type ConnectionStatus = z.infer<typeof statusResponse>["status"] | "loading" | "disabled" | "unavailable";
type ConnectionState = { status: ConnectionStatus; error: boolean; submitting: boolean };

const messages = {
  ja: {
    label: "API試用", start: "Microsoftで接続", renew: "再認証",
    disconnect: "接続を解除", connected: "APIを試用できます", busy: "認証を更新しています",
    disabled: "API試用は構成されていません", unavailable: "API接続状態を確認できません",
    failed: "API試用に接続できませんでした。Portalと同じMicrosoftアカウントでもう一度お試しください。",
  },
  en: {
    label: "API trial", start: "Connect with Microsoft", renew: "Reauthenticate",
    disconnect: "Disconnect", connected: "Ready to try the API", busy: "Refreshing authentication",
    disabled: "API trials are unavailable", unavailable: "Couldn't check the API connection",
    failed: "Couldn't connect to try the API. Try again with the Microsoft account you used to sign in to the Portal.",
  },
} as const;

/** 各Try画面の選択と接続状態だけを保持し、Bearer値をブラウザーへ出しません。 */
export function useTryAuthentication() {
  const [store] = useState(() => createStore<ConnectionState>(() => ({
    status: "loading", error: false, submitting: false,
  })));
  const selection = useStore(store);
  useEffect(() => {
    const cancellation = new AbortController();
    const outcome = new URL(window.location.href).searchParams.get("api-auth");
    if (outcome === "connected" || outcome === "failed") {
      store.setState({ error: outcome === "failed" });
    }
    async function refresh() {
      try {
        const response = await fetch("/api/api-auth/status", { cache: "no-store", signal: cancellation.signal });
        const status = response.status === 404 ? "disabled" :
          response.ok ? statusResponse.parse(await response.json()).status : "unavailable";
        if (!cancellation.signal.aborted) store.setState({ status });
      } catch {
        if (!cancellation.signal.aborted) store.setState({ status: "unavailable" });
      }
    }
    void refresh();
    const timer = window.setInterval(refresh, 5_000);
    return () => { cancellation.abort(); window.clearInterval(timer); };
  }, [store]);

  const credential: TryCredential | undefined = selection.status === "connected" ? { authentication: "bearer" } : undefined;
  return { store, selection, credential };
}

/** 試用に必要なBearer接続の開始、追加認証、解除を提供します。 */
export function TryAuthenticationControl({ model, locale, disabled = false, onDisconnect, keyTestTarget }: {
  model: ReturnType<typeof useTryAuthentication>; locale: Locale; disabled?: boolean; onDisconnect?: () => void; keyTestTarget?: SubscriptionTestTarget;
}) {
  const { store, selection } = model;
  const labels = messages[locale];

  async function start() {
    store.setState({ submitting: true, error: false });
    try {
      await startPortalApiAuthorization(window.location.pathname);
    } catch { store.setState({ submitting: false, error: true }); }
  }

  async function disconnect() {
    store.setState({ submitting: true, error: false });
    try {
      const response = await fetch("/api/api-auth/disconnect", { method: "POST" });
      if (!response.ok) throw new Error();
      onDisconnect?.();
      store.setState({ status: "disconnected" });
    } catch { store.setState({ error: true }); }
    finally { store.setState({ submitting: false }); }
  }

  const updating = disabled || selection.submitting;
  return <fieldset className="mb-3 min-w-0 rounded-xl border border-border bg-linear-to-br from-accent/60 to-card px-3.5 pt-2 pb-1.5">
    <legend className="px-1 text-xs font-semibold text-primary">{labels.label}</legend>
    <div className="mb-1 flex items-center gap-2 text-sm font-semibold">
      <ShieldCheck className="size-4 text-primary" aria-hidden="true" />Microsoft Entra
      {selection.status === "loading" && <LoaderCircle className="size-3.5 animate-spin text-muted-foreground" aria-hidden="true" />}
    </div>
    <div className="flex flex-wrap items-center gap-2">
      {selection.status === "disabled" && <span role="status" className="text-sm text-muted-foreground">{labels.disabled}</span>}
      {selection.status === "connected" && <>
        <span role="status" className="inline-flex w-full items-center gap-1.5 text-sm text-primary"><CircleCheck className="size-3.5" aria-hidden="true" />{labels.connected}</span>
        <Button type="button" variant="outline" size="sm" disabled={updating} onClick={disconnect}>{labels.disconnect}</Button>
        <Button type="button" variant="outline" size="sm" disabled={updating} onClick={start}>{labels.renew}</Button>
      </>}
      {selection.status === "busy" && <span role="status" className="text-sm text-muted-foreground">{labels.busy}</span>}
      {selection.status === "unavailable" && <span role="alert" className="text-sm text-muted-foreground">{labels.unavailable}</span>}
      {(selection.status === "disconnected" || selection.status === "reauthentication_required") &&
        <Button type="button" variant="outline" size="sm" disabled={updating} onClick={start}>
          {selection.status === "disconnected" ? labels.start : labels.renew}
        </Button>}
      {selection.error && <span role="alert" className="text-sm text-destructive">{labels.failed}</span>}
    </div>
    <div className="mt-2 border-t border-border pt-1"><SubscriptionTestButton initialTarget={keyTestTarget} disabled={updating} /></div>
  </fieldset>;
}
