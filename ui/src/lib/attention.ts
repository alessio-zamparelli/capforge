// "Needs attention" reasons for a capability, derivable from the list
// endpoint alone (the detail-only fields such as pipeline state are not
// part of CapInfo). The attention strip, tab count and list filter share
// this so they can never disagree.

import type { CapInfo } from "@/api";

export type AttentionCode =
  | "pending_delete"
  | "draft_error"
  | "draft_changed"
  | "missing_env"
  | "pending_shares"
  | "stale_instance"
  | "stale_model";

/** [singular, plural] so the strip reads "1 stale instance" or "2 stale instances". */
export const ATTENTION_LABELS: Record<AttentionCode, [string, string]> = {
  pending_delete: ["pending deletion", "pending deletions"],
  draft_error: ["draft error", "draft errors"],
  draft_changed: ["draft changed", "drafts changed"],
  missing_env: ["missing env", "missing env"],
  pending_shares: ["pending share", "pending shares"],
  stale_instance: ["stale instance", "stale instances"],
  stale_model: ["stale model", "stale models"],
};

export function attentionReasons(cap: CapInfo): AttentionCode[] {
  const reasons: AttentionCode[] = [];
  if (cap.pending_delete) reasons.push("pending_delete");
  if (cap.draft_error) reasons.push("draft_error");
  if (cap.draft_changed) reasons.push("draft_changed");
  if (cap.env.some((item) => item.required && !item.configured)) reasons.push("missing_env");
  if ((cap.shares ?? []).some((share) => share.state === "pending"))
    reasons.push("pending_shares");
  if (cap.served?.stale) reasons.push("stale_instance");
  if (cap.llm?.stale) reasons.push("stale_model");
  return reasons;
}
