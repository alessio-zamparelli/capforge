import { useCallback, useEffect, useRef, useState } from "react";
import { Copy, GitBranch, Globe, RefreshCw, RotateCcw, Terminal } from "lucide-react";
import { toast } from "sonner";
import * as api from "@/api";
import { isAuthError } from "@/api";
import type { CapDetail as CapDetailInfo, LogTail } from "@/api";
import { formatBytes, formatRelative } from "@/lib/format";
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Separator } from "@/components/ui/separator";
import { Spinner } from "@/components/ui/spinner";
import { Tabs, TabsList, TabsTrigger } from "@/components/ui/tabs";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { StatusBadge } from "@/components/StatusBadge";

type LogKind = "pipeline" | "scaffold" | "served";

const FOLLOW_MS = 2500;

export function CapabilityDetail({
  name,
  onChanged,
  onAuthLost,
}: {
  name: string;
  onChanged: () => Promise<void>;
  onAuthLost: () => void;
}) {
  const [detail, setDetail] = useState<CapDetailInfo | null>(null);
  const [logKind, setLogKind] = useState<LogKind>("pipeline");
  const [log, setLog] = useState<LogTail | null>(null);
  const [busy, setBusy] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [visible, setVisible] = useState(() => document.visibilityState === "visible");

  const logKindRef = useRef(logKind);
  useEffect(() => {
    logKindRef.current = logKind;
  }, [logKind]);

  const fail = (err: unknown) => {
    if (isAuthError(err)) {
      onAuthLost();
      return;
    }
    setError(err instanceof Error ? err.message : String(err));
  };

  const load = useCallback(async () => {
    try {
      const next = await api.capDetail(name);
      setDetail(next);
      if (logKindRef.current === "pipeline") setLog(next.log);
      setError(null);
    } catch (err) {
      fail(err);
    }
  }, [name, onAuthLost]);

  useEffect(() => {
    void load();
  }, [load]);

  useEffect(() => {
    const onVisibility = () => setVisible(document.visibilityState === "visible");
    document.addEventListener("visibilitychange", onVisibility);
    return () => document.removeEventListener("visibilitychange", onVisibility);
  }, []);

  // While this panel is mounted (its card is expanded) and the tab is
  // visible, follow the detail and the selected log tail so a push landing
  // via MCP is visible without clicking anything. Transient fetch errors are
  // swallowed here; manual refresh surfaces them.
  useEffect(() => {
    if (!visible) return;
    let cancelled = false;
    const tick = async () => {
      if (busy !== null) return;
      try {
        const next = await api.capDetail(name);
        if (cancelled) return;
        setDetail(next);
        if (logKindRef.current === "pipeline") {
          setLog(next.log);
        } else {
          const tail = await api.logs(name, logKindRef.current);
          if (!cancelled) setLog(tail);
        }
      } catch (err) {
        if (isAuthError(err)) onAuthLost();
      }
    };
    const timer = setInterval(tick, FOLLOW_MS);
    return () => {
      cancelled = true;
      clearInterval(timer);
    };
  }, [name, visible, busy, logKind, onAuthLost]);

  const refreshLog = async (kind: LogKind = logKind) => {
    setBusy("log");
    setError(null);
    try {
      setLog(await api.logs(name, kind));
    } catch (err) {
      fail(err);
    } finally {
      setBusy(null);
    }
  };

  const rollback = async (tag: string) => {
    setBusy(`rollback:${tag}`);
    setError(null);
    try {
      await api.rollback(name, tag);
      toast.success(`Rolled back to ${tag}.`);
      await load();
      await onChanged();
    } catch (err) {
      fail(err);
    } finally {
      setBusy(null);
    }
  };

  const pipeline = detail?.pipeline;
  const tags = detail?.tags ?? [];
  const pipelineTone =
    pipeline?.state === "promoted" || pipeline?.state === "unchanged"
      ? "ok"
      : pipeline?.state === "failed" || pipeline?.state === "interrupted"
        ? "danger"
        : pipeline?.state
          ? "warn"
          : "muted";

  return (
    <div className="flex flex-col gap-4">
      {detail?.pending_delete && (
        <Alert variant="destructive">
          <AlertTitle>Pending deletion</AlertTitle>
          <AlertDescription>
            An operator requested deletion of this capability. Purge it to remove all state,
            or cancel the request to keep it.
          </AlertDescription>
        </Alert>
      )}
      {detail?.draft_error && (
        <Alert variant="destructive">
          <AlertTitle>Draft error</AlertTitle>
          <AlertDescription>{detail.draft_error}</AlertDescription>
        </Alert>
      )}
      <div className="flex flex-col gap-2">
        <div className="flex flex-wrap items-center gap-2 text-sm font-medium">
          <GitBranch className="size-4" aria-hidden="true" />
          Pipeline
          {pipeline?.state && <StatusBadge tone={pipelineTone}>{pipeline.state}</StatusBadge>}
          {pipeline?.staging_id && (
            <span className="text-xs text-muted-foreground">{pipeline.staging_id}</span>
          )}
          {pipeline?.sha && (
            <code className="rounded bg-muted px-1.5 py-0.5 text-xs">
              {pipeline.sha.slice(0, 12)}
            </code>
          )}
        </div>
        {pipeline?.error && (
          <Alert variant="destructive">
            <AlertTitle>Pipeline error</AlertTitle>
            <AlertDescription>{pipeline.error}</AlertDescription>
          </Alert>
        )}
        <div className="flex flex-wrap items-center gap-2 text-xs text-muted-foreground">
          <span>data {detail?.data ?? "version"}</span>
          <span>draft {detail?.draft_changed ? "changed" : "current"}</span>
          {detail?.active_content_hash && <span>hash {detail.active_content_hash}</span>}
        </div>
        <div className="flex flex-wrap items-center gap-2">
          {detail?.runs_cli && (
            <Badge variant="secondary" className="gap-1">
              <Terminal data-icon="inline-start" />
              CLI
              <span className="font-mono text-[11px] font-normal">
                {detail.cli_entrypoint ?? "main.py"}
              </span>
            </Badge>
          )}
          {detail?.serves_web && (
            <Badge variant="outline" className="gap-1">
              <Globe data-icon="inline-start" />
              Web
              <span className="font-mono text-[11px] font-normal">
                {detail.web_entrypoint ?? "app.py"}:{detail.app}
              </span>
            </Badge>
          )}
          {detail?.serves_web && detail.web_route && (
            <a
              href={detail.web_route}
              target="_blank"
              rel="noreferrer"
              className="font-mono text-xs text-muted-foreground underline-offset-2 hover:text-foreground hover:underline"
            >
              {detail.web_route}
            </a>
          )}
        </div>
      </div>

      <Separator />

      <div className="flex flex-col gap-2">
        <h3 className="text-sm font-medium">Tags</h3>
        {tags.length === 0 ? (
          <p className="text-xs text-muted-foreground">No tags yet.</p>
        ) : (
          <Table>
            <TableHeader>
              <TableRow>
                <TableHead>Tag</TableHead>
                <TableHead>Created</TableHead>
                <TableHead>Hash</TableHead>
                <TableHead>Note</TableHead>
                <TableHead className="text-right">Action</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {[...tags].reverse().map((tag) => (
                <TableRow key={tag.tag}>
                  <TableCell>
                    <div className="flex items-center gap-2">
                      <code className="rounded bg-muted px-1.5 py-0.5 text-xs">{tag.tag}</code>
                      {tag.active && <Badge variant="secondary">active</Badge>}
                    </div>
                  </TableCell>
                  <TableCell className="text-xs text-muted-foreground">
                    {formatRelative(tag.created_at)}
                  </TableCell>
                  <TableCell className="max-w-40 truncate text-xs text-muted-foreground">
                    {tag.content_hash ?? "—"}
                  </TableCell>
                  <TableCell className="max-w-64 truncate text-xs text-muted-foreground">
                    {tag.note || "—"}
                  </TableCell>
                  <TableCell className="text-right">
                    {!tag.active && (
                      <Button
                        variant="outline"
                        size="sm"
                        onClick={() => void rollback(tag.tag)}
                        disabled={busy === `rollback:${tag.tag}`}
                      >
                        {busy === `rollback:${tag.tag}` ? (
                          <Spinner data-icon="inline-start" />
                        ) : (
                          <RotateCcw data-icon="inline-start" />
                        )}
                        Roll back
                      </Button>
                    )}
                  </TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        )}
        {detail && detail.pruned.length > 0 && (
          <p className="text-xs text-muted-foreground">Pruned: {detail.pruned.join(", ")}</p>
        )}
      </div>

      <Separator />

      <div className="flex flex-col gap-2">
        <div className="flex flex-wrap items-center gap-2">
          <h3 className="text-sm font-medium">Logs</h3>
          {visible ? (
            <span className="flex items-center gap-1.5 text-xs text-muted-foreground">
              <span className="relative flex size-2">
                <span className="absolute inline-flex h-full w-full animate-ping rounded-full bg-emerald-400 opacity-60" />
                <span className="relative inline-flex size-2 rounded-full bg-emerald-400" />
              </span>
              live
            </span>
          ) : (
            <span className="text-xs text-muted-foreground">paused (tab hidden)</span>
          )}
          <Tabs
            value={logKind}
            onValueChange={(value) => {
              const kind = value as LogKind;
              setLogKind(kind);
              void refreshLog(kind);
            }}
          >
            <TabsList>
              <TabsTrigger value="pipeline">pipeline</TabsTrigger>
              <TabsTrigger value="scaffold">scaffold</TabsTrigger>
              <TabsTrigger value="served">served</TabsTrigger>
            </TabsList>
          </Tabs>
          <Button
            variant="outline"
            size="sm"
            disabled={!log?.text}
            onClick={() => {
              void navigator.clipboard
                .writeText(log?.text ?? "")
                .then(() => toast.success("Log copied."));
            }}
          >
            <Copy data-icon="inline-start" />
            Copy
          </Button>
          <Button
            variant="outline"
            size="sm"
            onClick={() => void refreshLog()}
            disabled={busy !== null}
          >
            {busy === "log" ? (
              <Spinner data-icon="inline-start" />
            ) : (
              <RefreshCw data-icon="inline-start" />
            )}
            Refresh
          </Button>
        </div>
        <pre className="max-h-64 overflow-auto rounded-lg bg-muted p-3 text-xs whitespace-pre-wrap">
          {log?.text || "(no log yet)"}
        </pre>
        {log?.truncated && (
          <p className="text-xs text-muted-foreground">
            Showing the most recent tail
            {log.bytes > 0 ? ` (${formatBytes(log.bytes)})` : ""}.
          </p>
        )}
      </div>

      {error && (
        <Alert variant="destructive">
          <AlertTitle>Action failed</AlertTitle>
          <AlertDescription>{error}</AlertDescription>
        </Alert>
      )}
    </div>
  );
}
