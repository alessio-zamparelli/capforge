import { useCallback, useEffect, useMemo, useState } from "react";
import { RefreshCw, Search } from "lucide-react";
import { toast } from "sonner";
import * as api from "@/api";
import { isAuthError } from "@/api";
import type { CapInfo } from "@/api";
import { ATTENTION_LABELS, attentionReasons, type AttentionCode } from "@/lib/attention";
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import {
  Empty,
  EmptyDescription,
  EmptyHeader,
  EmptyTitle,
} from "@/components/ui/empty";
import { Skeleton } from "@/components/ui/skeleton";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { AuthPage } from "@/components/AuthPage";
import { CapabilityList } from "@/components/CapabilityList";
import { ModelsPage } from "@/components/ModelsPage";
import { SharesPage } from "@/components/SharesPage";

const POLL_MS = 3000;
const TABS = ["capabilities", "models", "auth", "shares"] as const;

const FILTERS = [
  { value: "all", label: "all" },
  { value: "running", label: "running" },
  { value: "stopped", label: "stopped" },
  { value: "attention", label: "needs attention" },
  { value: "cli", label: "cli" },
  { value: "web", label: "web" },
] as const;

function initialTab(): string {
  const tab = new URLSearchParams(window.location.search).get("tab");
  return tab && (TABS as readonly string[]).includes(tab) ? tab : "capabilities";
}

function capFromHash(): string | null {
  const match = window.location.hash.match(/^#cap=([a-z0-9_]+)$/);
  return match ? match[1] : null;
}

export default function Dashboard({ onAuthLost }: { onAuthLost: () => void }) {
  const [caps, setCaps] = useState<CapInfo[] | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [tab, setTab] = useState<string>(initialTab);
  const [openCap, setOpenCap] = useState<string | null>(capFromHash);
  const [query, setQuery] = useState("");
  const [filter, setFilter] = useState<string>("all");

  const refresh = useCallback(async () => {
    try {
      setCaps(await api.caps());
      setError(null);
    } catch (err) {
      if (isAuthError(err)) {
        onAuthLost();
        return;
      }
      setError(err instanceof Error ? err.message : String(err));
    }
  }, [onAuthLost]);

  useEffect(() => {
    void refresh();
    const timer = setInterval(() => void refresh(), POLL_MS);
    return () => clearInterval(timer);
  }, [refresh]);

  // Keep the view shareable: ?tab= and #cap=<name> mirror local state.
  useEffect(() => {
    const url = new URL(window.location.href);
    if (tab === "capabilities") url.searchParams.delete("tab");
    else url.searchParams.set("tab", tab);
    if (openCap) url.hash = `cap=${openCap}`;
    else url.hash = "";
    window.history.replaceState(null, "", url);
  }, [tab, openCap]);

  useEffect(() => {
    const onHashChange = () => setOpenCap(capFromHash());
    window.addEventListener("hashchange", onHashChange);
    return () => window.removeEventListener("hashchange", onHashChange);
  }, []);

  const attention = useMemo(() => {
    const byCode = new Map<AttentionCode, CapInfo[]>();
    let count = 0;
    for (const cap of caps ?? []) {
      const reasons = attentionReasons(cap);
      if (reasons.length > 0) count += 1;
      for (const reason of reasons) {
        const list = byCode.get(reason) ?? [];
        list.push(cap);
        byCode.set(reason, list);
      }
    }
    return { count, byCode };
  }, [caps]);

  useEffect(() => {
    document.title =
      attention.count > 0 ? `(${attention.count}) capforge console` : "capforge console";
  }, [attention.count]);

  const act = useCallback(
    async (name: string, action: "start" | "stop" | "restart") => {
      setBusy(`${name}:${action}`);
      try {
        await api.control(name, action);
        toast.success(`${name} ${action === "restart" ? "restarted" : `${action}ed`}.`);
        await refresh();
      } catch (err) {
        if (isAuthError(err)) {
          onAuthLost();
          return;
        }
        toast.error(err instanceof Error ? err.message : String(err));
      } finally {
        setBusy(null);
      }
    },
    [refresh, onAuthLost]
  );

  const visibleCaps = useMemo(() => {
    const q = query.trim().toLowerCase();
    return (caps ?? []).filter((cap) => {
      if (q && !cap.name.toLowerCase().includes(q)) return false;
      if (filter.startsWith("reason:")) {
        return attentionReasons(cap).includes(filter.slice(7) as AttentionCode);
      }
      switch (filter) {
        case "running":
          return cap.served?.status === "running";
        case "stopped":
          return cap.serves_web && cap.served?.status !== "running";
        case "attention":
          return attentionReasons(cap).length > 0;
        case "cli":
          return cap.runs_cli;
        case "web":
          return cap.serves_web;
        default:
          return true;
      }
    });
  }, [caps, query, filter]);

  const jumpTo = (code: AttentionCode) => {
    setTab("capabilities");
    if (filter === `reason:${code}`) {
      setFilter("all");
      return;
    }
    setFilter(`reason:${code}`);
    const first = attention.byCode.get(code)?.[0];
    if (first) setOpenCap(first.name);
  };

  return (
    <div className="mx-auto flex w-full max-w-5xl flex-col gap-4 p-6">
      <header className="flex flex-wrap items-end justify-between gap-3">
        <div>
          <h1 className="text-xl font-semibold">capforge console</h1>
          <p className="text-sm text-muted-foreground">
            Capabilities, tags, environment, models, identity providers and shared folders.
          </p>
        </div>
        <Button variant="outline" size="sm" onClick={() => void refresh()}>
          <RefreshCw data-icon="inline-start" />
          Refresh
        </Button>
      </header>

      <Tabs value={tab} onValueChange={setTab}>
        <TabsList className="max-w-full overflow-x-auto">
          <TabsTrigger value="capabilities" className="gap-1.5">
            Capabilities
            {attention.count > 0 && (
              <Badge
                variant="outline"
                className="border-amber-400/40 bg-amber-400/10 text-amber-300"
              >
                {attention.count}
              </Badge>
            )}
          </TabsTrigger>
          <TabsTrigger value="models">Models</TabsTrigger>
          <TabsTrigger value="auth">Authentication</TabsTrigger>
          <TabsTrigger value="shares">Shared folders</TabsTrigger>
        </TabsList>

        <TabsContent value="capabilities" className="flex flex-col gap-4">
          {error && (
            <Alert variant="destructive">
              <AlertTitle>Console request failed</AlertTitle>
              <AlertDescription>{error}</AlertDescription>
            </Alert>
          )}

          {caps !== null && caps.length > 0 && (
            <div className="flex flex-col gap-2">
              <div className="flex flex-wrap items-center gap-2">
                <div className="relative">
                  <Search
                    className="absolute left-2 top-1/2 size-4 -translate-y-1/2 text-muted-foreground"
                    aria-hidden="true"
                  />
                  <Input
                    value={query}
                    onChange={(event) => setQuery(event.target.value)}
                    placeholder="Search capabilities…"
                    className="w-56 pl-8"
                  />
                </div>
                {FILTERS.map((item) => (
                  <Button
                    key={item.value}
                    type="button"
                    variant={filter === item.value ? "secondary" : "outline"}
                    size="sm"
                    onClick={() => setFilter(item.value)}
                  >
                    {item.label}
                  </Button>
                ))}
              </div>
              {attention.count > 0 && (
                <div className="flex flex-wrap items-center gap-2 text-xs">
                  <span className="text-muted-foreground">needs attention:</span>
                  {(Object.keys(ATTENTION_LABELS) as AttentionCode[]).map((code) => {
                    const list = attention.byCode.get(code);
                    if (!list || list.length === 0) return null;
                    return (
                      <Button
                        key={code}
                        type="button"
                        variant={filter === `reason:${code}` ? "secondary" : "outline"}
                        size="sm"
                        onClick={() => jumpTo(code)}
                      >
                        {list.length} {ATTENTION_LABELS[code][list.length > 1 ? 1 : 0]}
                      </Button>
                    );
                  })}
                </div>
              )}
            </div>
          )}

          {caps === null ? (
            <div className="flex flex-col gap-2">
              <Skeleton className="h-16 w-full" />
              <Skeleton className="h-16 w-full" />
              <Skeleton className="h-16 w-full" />
            </div>
          ) : caps.length === 0 ? (
            <Empty>
              <EmptyHeader>
                <EmptyTitle>No capabilities yet</EmptyTitle>
                <EmptyDescription>
                  Scaffold one through the MCP surface. It will appear here with its tags,
                  environment and pipeline state.
                </EmptyDescription>
              </EmptyHeader>
            </Empty>
          ) : visibleCaps.length === 0 ? (
            <Empty>
              <EmptyHeader>
                <EmptyTitle>No capabilities match</EmptyTitle>
                <EmptyDescription>
                  Adjust the search or filter to see the rest of the {caps.length} capability
                  {caps.length === 1 ? "" : "ies"}.
                </EmptyDescription>
              </EmptyHeader>
            </Empty>
          ) : (
            <CapabilityList
              caps={visibleCaps}
              busy={busy}
              openCap={openCap}
              onOpenChange={(name, open) => setOpenCap(open ? name : null)}
              onAct={act}
              onChanged={refresh}
              onAuthLost={onAuthLost}
            />
          )}
        </TabsContent>

        <TabsContent value="models">
          <ModelsPage onAuthLost={onAuthLost} />
        </TabsContent>

        <TabsContent value="auth">
          <AuthPage onAuthLost={onAuthLost} />
        </TabsContent>

        <TabsContent value="shares">
          <SharesPage onAuthLost={onAuthLost} />
        </TabsContent>
      </Tabs>
    </div>
  );
}
