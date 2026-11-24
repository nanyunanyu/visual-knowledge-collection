export type Data = Record<string, any>;
export type CollectorConfig = {
  policy: "open" | "strict";
  allow_private_hosts: boolean;
  max_image_mib: number;
  resolution_mode: "any" | "720p" | "1080p" | "custom";
  custom_long_edge: number;
  custom_short_edge: number;
};
export const visionLabels = {
  recognition_pending: "待识别", recognition_running: "识图中", recognition_failed: "识别失败",
  generation_pending: "待生成", generation_running: "生成中", generation_failed: "生成失败",
  generated: "已生成", unrelated: "不相关", uncertain: "不确定", not_applicable: "未纳入 AI 处理",
} as const;
export type VisionState = keyof typeof visionLabels;
export type VisionSummary = {
  counts: Partial<Record<VisionState, number>>;
  failures: { id: string; file: string; state: VisionState; error: string }[];
  job: { status: "running" | "completed" | "failed" | "cancelled"; kind: "retry" | "recheck"; total: number; processed: number; error: string } | null;
  can_retry: boolean;
  can_recheck: boolean;
  legacy_recheck_count: number;
  review_running: boolean;
};
export type ReviewVisionJob = {
  id: string; status: "running" | "completed" | "failed" | "cancelled"; total: number; processed: number;
  generated: number; unrelated: number; uncertain: number; failed: number; skipped: number; error: string;
};
export type Annotation = Record<"discipline" | "subfield" | "image_type" | "knowledge_point" | "description", string>;
export type VisionResult = { vision_state: VisionState; vision_note: string; vision_error: string; suggestion: Annotation | null; applied: boolean; discarded?: boolean };
export async function api<T = Data>(path: string, options?: RequestInit): Promise<T> {
  const response = await fetch("/api" + path, options);
  if (!response.ok) {
    const body = await response.json().catch(() => ({}));
    throw new Error(typeof body.detail === "string" ? body.detail : `请求失败 (${response.status})`);
  }
  return response.json();
}
export function date(value?: string) { return value ? new Date(value).toLocaleString("zh-CN", { hour12: false }) : "—"; }
export const statusText: Record<string, string> = { pending: "待复核", approved: "已通过", rejected: "已拒绝", pass: "检查通过", review: "需确认", reject: "不合格", imported: "已导入", queued: "排队中", running: "运行中", completed: "已完成", completed_with_errors: "部分失败", failed: "失败", cancelled: "已取消", succeeded: "成功", partial: "可续采", no_images: "无新增", warning: "提示" };
export const statusType: Record<string, string> = { pending: "warning", approved: "success", rejected: "danger", pass: "success", review: "warning", reject: "danger", imported: "info", queued: "info", running: "primary", completed: "success", completed_with_errors: "warning", failed: "danger", cancelled: "info", succeeded: "success", partial: "warning", no_images: "info", warning: "warning" };
