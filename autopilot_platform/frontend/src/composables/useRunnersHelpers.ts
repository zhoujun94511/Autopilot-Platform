import type { Runner, RunnerInventoryDevice } from "../api";

export const NESTED_DEVICE_PAGE_SIZE = 20;

export function clampPage(total: number, page: number, pageSize: number): number {
  const pages = Math.max(1, Math.ceil(Math.max(0, total) / Math.max(1, pageSize)));
  return Math.min(Math.max(1, page), pages);
}

export function slicePage<T>(rows: T[], page: number, pageSize: number): T[] {
  const size = Math.max(1, pageSize);
  const start = (clampPage(rows.length, page, size) - 1) * size;
  return rows.slice(start, start + size);
}

export function formatRunnerTime(iso?: string | null): string {
  if (!iso) return "-";
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? iso : d.toLocaleString();
}

export function occupancyKindLabel(kind?: string): string {
  if (kind === "job") return "任务占用";
  if (kind === "reservation") return "设备预占";
  return "占用";
}

export function visibleCapabilities(r: Runner): string[] {
  return (r.capabilities || []).slice(0, 4);
}

export function hiddenCapabilityCount(r: Runner): number {
  return Math.max(0, (r.capabilities || []).length - 4);
}

export function inventoryHaystack(d: RunnerInventoryDevice): string {
  return [d.udid, d.name, d.model, d.platform, d.os_version].join(" ").toLowerCase();
}
