"use client";

import { createContext, useContext, useEffect, useId, useRef, useState, type FormEvent } from "react";
import { useStore } from "zustand";
import { createStore } from "zustand/vanilla";
import { ArrowUpRight, Check, CircleAlert, CircleCheck, Info, KeyRound, LoaderCircle, ScanFace, Sparkles, X } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Dialog, DialogClose, DialogContent, DialogDescription, DialogTitle, DialogTrigger } from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import {
  nextSubscriptionConnection, readSubscriptionTestResponse, type SubscriptionTestConnection,
  type SubscriptionTestDisplayResult, type SubscriptionTestTarget,
} from "@/lib/api-auth/subscription-test-contract";
import type { Dictionary } from "@/lib/i18n/dictionaries";

type Copy = Dictionary["connectionTest"];
type TestView = {
  target: SubscriptionTestTarget; hasKey: boolean; pending: boolean;
  result: SubscriptionTestDisplayResult | null;
  connection: SubscriptionTestConnection | null;
};

/** ヘッダーと試用画面の入口に、サーバーで選んだ言語の文言を渡します。 */
export const ConnectionTestCopy = createContext<Copy | null>(null);

/** 入力したキーは送信時に消去し、Graphの本人接続中だけ元タブのメモリで保持します。 */
function SubscriptionTestForm({ labels, initialTarget }: { labels: Copy; initialTarget: SubscriptionTestTarget }) {
  const id = useId();
  const keyInput = useRef<HTMLInputElement>(null);
  const request = useRef<AbortController | null>(null);
  const resumeKey = useRef<string | null>(null);
  const [view] = useState(() => createStore<TestView>(() => ({
    target: initialTarget, hasKey: false, pending: false, result: null, connection: null,
  })));
  const { target, hasKey, pending, result, connection } = useStore(view);

  useEffect(() => {
    const input = keyInput.current;
    function clear() {
      if (input) input.value = "";
      resumeKey.current = null;
      request.current?.abort();
      request.current = null;
    }
    function onPageHide() {
      clear();
      view.setState({ hasKey: false, pending: false, result: null, connection: null });
    }
    window.addEventListener("pagehide", onPageHide);
    return () => { window.removeEventListener("pagehide", onPageHide); clear(); };
  }, [view]);

  useEffect(() => {
    if (!connection) return;
    const timer = window.setTimeout(() => {
      if (view.getState().connection !== connection) return;
      resumeKey.current = null;
      request.current?.abort();
      request.current = null;
      view.setState({ connection: null, pending: false, result: { status: "expired" } });
    }, Math.max(0, connection.expiresAt - Date.now()));
    return () => window.clearTimeout(timer);
  }, [connection, view]);

  function reset(nextTarget: SubscriptionTestTarget) {
    resumeKey.current = null;
    if (keyInput.current) keyInput.current.value = "";
    view.setState({ target: nextTarget, connection: null, result: null, hasKey: false });
  }

  async function test(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    // ダイアログは試用フォームの子からも開くため、React の送信イベントを親へ伝えません。
    event.stopPropagation();
    const input = keyInput.current;
    if (!input || request.current) return;
    if (connection && connection.expiresAt <= Date.now()) {
      resumeKey.current = null;
      view.setState({ connection: null, result: { status: "expired" } });
      return;
    }
    const key = connection ? resumeKey.current : input.value;
    if (!key) return;
    const controller = new AbortController();
    request.current = controller;
    view.setState({ pending: true, result: null, hasKey: false });
    input.value = "";
    let result: SubscriptionTestDisplayResult;
    try {
      const response = await fetch("/api/api-auth/test-subscription", {
        method: "POST", cache: "no-store", credentials: "same-origin", redirect: "error",
        headers: { "Content-Type": "application/json", "api-key": key },
        body: JSON.stringify(connection ? { target: "graph", action: "resume", flowId: connection.flowId } : { target }),
        signal: controller.signal,
      });
      result = await readSubscriptionTestResponse(response);
    } catch {
      result = { status: "network" };
    }
    if (controller.signal.aborted) return;
    request.current = null;
    let next = target === "graph" ? nextSubscriptionConnection(connection, result) : null;
    if (next && next.expiresAt <= Date.now()) {
      next = null;
      result = { status: "expired" };
    }
    resumeKey.current = next ? key : null;
    view.setState({ pending: false, result, connection: next });
  }

  const accepted = result?.status === "connected";
  const attention = result?.status === "sign_in_required" || result?.status === "pending" || result?.status === "rate_limited";
  const ResultIcon = accepted ? CircleCheck : attention ? Info : CircleAlert;
  return <form onSubmit={test} className="space-y-5 p-5 sm:p-6">
    <fieldset disabled={pending}>
      <legend className="mb-2 text-sm font-semibold">{labels.target}</legend>
      <div className="grid grid-cols-2 gap-2">
        {(["responses", "graph"] as const).map((value) => {
          const Icon = value === "responses" ? Sparkles : ScanFace;
          return <label key={value} className="min-w-0 cursor-pointer">
            <input type="radio" className="peer sr-only" name={id + "-target"} checked={target === value}
              value={value} onChange={() => reset(value)} />
            <span className="flex h-full min-w-0 items-center gap-2 rounded-xl border border-border bg-card p-3 font-medium transition-colors hover:border-primary/50 peer-checked:border-primary peer-checked:bg-accent peer-checked:text-primary peer-focus-visible:ring-3 peer-focus-visible:ring-ring/60 peer-disabled:opacity-60">
              <Icon className="size-4 shrink-0" aria-hidden="true" /><span>{labels[value]}</span>
              {target === value && <Check className="ml-auto size-3.5 shrink-0" aria-hidden="true" />}
            </span>
          </label>;
        })}
      </div>
      <p className="mt-2 text-sm text-muted-foreground">{target === "responses" ? labels.responsesHint : labels.graphHint}</p>
    </fieldset>
    <div hidden={Boolean(connection)}>
      <label htmlFor={id + "-key"} className="mb-2 block text-sm font-semibold">{labels.key}</label>
      <div className="relative">
        <Input id={id + "-key"} ref={keyInput} type="password" autoComplete="off" autoCapitalize="none" spellCheck={false}
          aria-describedby={id + "-privacy"} disabled={pending || Boolean(connection)} required placeholder={labels.placeholder}
          className="h-11 bg-white pr-11 placeholder:font-sans"
          onChange={(event) => view.setState({ hasKey: event.currentTarget.value.length > 0, result: null })} />
        {hasKey && <Button type="button" size="icon-sm" variant="ghost" aria-label={labels.clear} title={labels.clear}
          className="absolute top-1/2 right-1.5 -translate-y-1/2" onClick={() => {
            if (keyInput.current) { keyInput.current.value = ""; keyInput.current.focus(); }
            view.setState({ hasKey: false, result: null });
          }}><X aria-hidden="true" /></Button>}
      </div>
      <p id={id + "-privacy"} className="mt-2 text-sm text-muted-foreground">{labels.privacy}</p>
    </div>
    <div role="status" aria-live="polite" aria-atomic="true" className="empty:hidden">
      {result && <div className={`flex items-start gap-2.5 rounded-lg border p-3 text-sm ${accepted ? "border-emerald-200 bg-emerald-50 text-emerald-900" : attention ? "border-amber-200 bg-amber-50 text-amber-950" : "border-rose-200 bg-rose-50 text-rose-950"}`}>
        <ResultIcon className="mt-1 size-4 shrink-0" aria-hidden="true" />
        <div><p>{result.status === "connected" ? (target === "graph" ? labels.graphSuccess : labels.success) : labels[result.status]}</p>
          {result.portalStatus !== undefined && <p className="mt-1 font-mono text-xs">{labels.portalRequest} · HTTP {result.portalStatus}</p>}
          {result.upstreamStatus !== undefined && <p className="mt-1 font-mono text-xs">{labels.gatewayResponse} · HTTP {result.upstreamStatus}</p>}
        </div>
      </div>}
    </div>
    {connection && <div className="space-y-2">
      <Button asChild variant="outline" className="w-full">
        <a href={connection.loginUrl} target="_blank" rel="noopener noreferrer" referrerPolicy="no-referrer">
          {labels.openSignIn}<ArrowUpRight aria-hidden="true" />
        </a>
      </Button>
      <p className="text-sm text-muted-foreground">{labels.returnToTest}</p>
    </div>}
    <Button type="submit" disabled={pending || (!connection && !hasKey)} className="h-11 w-full gap-2">
      {pending ? <LoaderCircle className="size-4 animate-spin" aria-hidden="true" /> : <ArrowUpRight className="size-4" aria-hidden="true" />}
      {pending ? labels.testing : connection ? labels.checkSignIn : labels.submit}
    </Button>
    {connection && <Button type="button" variant="ghost" disabled={pending} onClick={() => reset(target)}>
      {labels.cancelConnection}
    </Button>}
  </form>;
}

/** 試用フォームの送信や本人接続を変えずに、購読キーの接続結果を確認できます。 */
export function SubscriptionTestButton({ compact = false, initialTarget = "responses", disabled = false }: {
  compact?: boolean; initialTarget?: SubscriptionTestTarget; disabled?: boolean;
}) {
  const labels = useContext(ConnectionTestCopy);
  const [open, setOpen] = useState(false);
  if (!labels) return null;
  return <Dialog open={open} onOpenChange={setOpen}>
    <DialogTrigger asChild>
      <Button type="button" variant={compact ? "outline" : "ghost"} disabled={disabled} aria-label={labels.button} title={labels.button}
        className={compact ? "h-9 gap-2 bg-white px-2.5 text-primary" : "h-auto min-h-9 max-w-full justify-start gap-2 whitespace-normal px-0 text-left text-primary hover:bg-transparent hover:underline"}>
        <KeyRound aria-hidden="true" /><span className={compact ? "hidden md:inline" : ""}>{labels.button}</span>
      </Button>
    </DialogTrigger>
    <DialogContent showCloseButton={false} className="max-h-[calc(100dvh-2rem)] gap-0 overflow-y-auto rounded-2xl border border-border p-0 shadow-xl sm:max-w-lg">
      <header className="relative border-b border-border bg-linear-to-br from-accent to-card px-5 pt-6 pb-5 sm:px-6">
        <span className="mb-3 flex size-10 items-center justify-center rounded-xl bg-primary text-primary-foreground"><KeyRound aria-hidden="true" className="size-5" /></span>
        <DialogTitle className="text-xl font-semibold tracking-tight sm:text-2xl">{labels.title}</DialogTitle>
        <DialogDescription className="mt-2 leading-relaxed">{labels.description}</DialogDescription>
        <DialogClose asChild><Button type="button" variant="ghost" size="icon-sm" className="absolute top-3 right-3" aria-label={labels.close}>
          <X aria-hidden="true" />
        </Button></DialogClose>
      </header>
      {open && <SubscriptionTestForm labels={labels} initialTarget={initialTarget} />}
    </DialogContent>
  </Dialog>;
}
