import { Badge } from "@/components/ui/badge";

export type StatusTone = "muted" | "ok" | "warn" | "danger";

/**
 * Semantic status badge. Amber (warn) is for caution — pending approvals,
 * stale instances, changed drafts; red (danger) is reserved for actual
 * failures and missing prerequisites.
 */
export function StatusBadge({
  children,
  tone = "muted",
}: {
  children: React.ReactNode;
  tone?: StatusTone;
}) {
  if (tone === "danger") return <Badge variant="destructive">{children}</Badge>;
  if (tone === "warn") {
    return (
      <Badge variant="outline" className="border-amber-400/40 bg-amber-400/10 text-amber-300">
        {children}
      </Badge>
    );
  }
  if (tone === "ok") return <Badge variant="secondary">{children}</Badge>;
  return <Badge variant="outline">{children}</Badge>;
}

export function ShareAccessBadge({ access }: { access: "ro" | "rw" | null }) {
  if (!access) return <Badge variant="outline">none</Badge>;
  return <Badge variant={access === "rw" ? "default" : "secondary"}>{access}</Badge>;
}
