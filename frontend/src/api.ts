export type Data = Record<string, any>;
export async function api<T = Data>(path: string, options?: RequestInit): Promise<T> {
  const response = await fetch("/api" + path, options);
  if (!response.ok) {
    const body = await response.json().catch(() => ({}));
    throw new Error(typeof body.detail === "string" ? body.detail : `请求失败 (${response.status})`);
  }
  return response.json();
}
export function date(value?: string) { return value ? new Date(value).toLocaleString("zh-CN", { hour12: false }) : "—"; }
export const statusText: Record<string, string> = { pending: "待复核", approved: "已通过", rejected: "已拒绝", pass: "检查通过", review: "需确认", reject: "不合格", imported: "已导入", queued: "排队中", running: "运行中", completed: "已完成", completed_with_errors: "部分失败", failed: "失败", cancelled: "已取消", succeeded: "成功", partial: "部分可用", warning: "提示" };
export const statusType: Record<string, string> = { pending: "warning", approved: "success", rejected: "danger", pass: "success", review: "warning", reject: "danger", imported: "info", queued: "info", running: "primary", completed: "success", completed_with_errors: "warning", failed: "danger", cancelled: "info", succeeded: "success", partial: "warning", warning: "warning" };
