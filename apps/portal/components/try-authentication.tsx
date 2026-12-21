"use client";

import { useCallback, useContext, useEffect, useId, useMemo, useState } from "react";
import { useStore } from "zustand";
import { createStore } from "zustand/vanilla";
import { z } from "zod";
import { CircleCheck, KeyRound, LoaderCircle, ShieldCheck } from "lucide-react";
import { Button } from "@/components/ui/button";
import { ConnectionTestCopy } from "@/components/subscription-connection-test";
import { Input } from "@/components/ui/input";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { startPortalApiAuthorization } from "@/lib/api-auth/browser";
import { subscriptionKeySchema, type TryAuthentication, type TryCredential } from "@/lib/api-auth/try-credential";
import type { Locale } from "@/lib/i18n/config";

const statusResponse = z.object({ status: z.enum(["disconnected", "connected", "busy", "reauthentication_required"]) });
type ConnectionStatus = z.infer<typeof statusResponse>["status"] | "loading" | "disabled" | "unavailable";
type ConnectionState = { authentication: TryAuthentication; revision: number; status: ConnectionStatus; error: boolean; submitting: boolean };

const messages = {
  ja: {
    label: "API試用", start: "Microsoftで接続", renew: "再認証",
    disconnect: "接続を解除", connected: "APIを試用できます", busy: "認証を更新しています",
    disabled: "Entra によるAPI試用は構成されていません", unavailable: "API接続状態を確認できません",
    failed: "API試用に接続できませんでした。Portalと同じMicrosoftアカウントでもう一度お試しください。",
  },
  en: {
    label: "API trial", start: "Connect with Microsoft", renew: "Reauthenticate",
    disconnect: "Disconnect", connected: "Ready to try the API", busy: "Refreshing authentication",
    disabled: "Trials with Entra are unavailable", unavailable: "Couldn't check the API connection",
    failed: "Couldn't connect to try the API. Try again with the Microsoft account you used to sign in to the Portal.",
  },
} as const;

/** 各Try画面の選択と接続状態だけを保持し、Bearer値をブラウザーへ出しません。 */
export function useTryAuthentication() {
  const [store] = useState(() => createStore<ConnectionState>(() => ({
    authentication: "bearer", revision: 0, status: "loading", error: false, submitting: false,
  })));
  const selection = useStore(store);
  const [key, setKey] = useState("");

  const changeCredential = useCallback((authentication: TryAuthentication, value = "") => {
    setKey(value);
    store.setState((state) => ({ authentication, revision: state.revision + 1, error: false }));
  }, [store]);

  useEffect(() => {
    const clear = () => changeCredential("bearer");
    window.addEventListener("pagehide", clear);
    return () => window.removeEventListener("pagehide", clear);
  }, [changeCredential]);
  useEffect(() => {
    if (selection.authentication !== "bearer") return;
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
  }, [selection.authentication, store]);

  const credential = useMemo<TryCredential | undefined>(() => {
    if (selection.authentication === "subscription") {
      const parsed = subscriptionKeySchema.safeParse(key);
      return parsed.success ? { authentication: "subscription", subscriptionKey: parsed.data } : undefined;
    }
    return selection.status === "connected" ? { authentication: "bearer" } : undefined;
  }, [key, selection.authentication, selection.status]);
  return { store, selection, credential, key, changeCredential };
}

/** 開いているAPIに対して、本人のアクセストークンか手入力の購読キーを選択します。 */
export function TryAuthenticationControl({ model, locale, disabled = false, onDisconnect, onCredentialChange }: {
  model: ReturnType<typeof useTryAuthentication>; locale: Locale; disabled?: boolean; onDisconnect?: () => void; onCredentialChange?: () => void;
}) {
  const { store, selection, key } = model;
  function changeCredential(method: TryAuthentication, value = "") {
    if (method === selection.authentication && value === key) return;
    onCredentialChange?.();
    model.changeCredential(method, value);
  }
  const id = useId();
  const copy = useContext(ConnectionTestCopy);
  if (!copy) throw new Error("Missing trial authentication labels");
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
      onCredentialChange?.();
      store.setState({ status: "disconnected" });
    } catch { store.setState({ error: true }); }
    finally { store.setState({ submitting: false }); }
  }

  const updating = disabled || selection.submitting;
  const invalid = key.length > 0 && !model.credential;
  return <fieldset className="mb-3 min-w-0 rounded-xl border border-border bg-card px-3 py-2.5">
    <legend className="px-1 text-xs font-semibold text-primary">{copy.method}</legend>
    <Tabs value={selection.authentication} onValueChange={(value) => {
      if (!updating && value !== store.getState().authentication &&
          (value === "bearer" || value === "subscription")) changeCredential(value);
    }}>
      <TabsList aria-label={copy.method} className="grid h-auto w-full grid-cols-2">
        <TabsTrigger value="bearer" disabled={updating} className="h-auto min-w-0 py-1.5 text-xs whitespace-normal">
          <ShieldCheck aria-hidden="true" />{copy.entra}
        </TabsTrigger>
        <TabsTrigger value="subscription" disabled={updating} className="h-auto min-w-0 py-1.5 text-xs whitespace-normal">
          <KeyRound aria-hidden="true" />{copy.key}
        </TabsTrigger>
      </TabsList>
      <TabsContent value="subscription" className="space-y-2">
        <div className="flex items-center gap-2">
          <Input id={id} type="password" value={key} autoComplete="off" autoCapitalize="none"
            spellCheck={false} disabled={updating} aria-label={copy.key} aria-describedby={id + "-note"}
            aria-invalid={invalid} placeholder={copy.placeholder}
            onChange={(event) => changeCredential("subscription", event.target.value)} />
          <Button type="button" variant="outline" size="sm" disabled={updating || !key}
            onClick={() => changeCredential("subscription")}>{copy.clear}</Button>
        </div>
        <p id={id + "-note"} className={invalid ? "text-xs text-destructive" : "text-xs leading-relaxed text-muted-foreground"}>
          {invalid ? copy.invalidKey : copy.tryPrivacy}
        </p>
      </TabsContent>
      <TabsContent value="bearer" className="flex flex-wrap items-center gap-2">
        {selection.status === "loading" && <LoaderCircle className="size-3.5 animate-spin text-muted-foreground" aria-label={labels.label} />}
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
      </TabsContent>
    </Tabs>
  </fieldset>;
}
