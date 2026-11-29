"use client";

/**
 * Agent 实时活动：工具调用卡片 + 写操作审批卡片。
 * 数据来自 SSE 的 tool_call / tool_result / approval_required 事件，展示的是真实发生的调用。
 */

export type ToolActivity = {
  callId: string;
  toolName: string;
  arguments?: Record<string, unknown>;
  status: "running" | "completed" | "failed" | "rejected";
  errorCode?: string | null;
  durationMs?: number | null;
  summary?: Record<string, unknown>;
};

export type PendingApproval = {
  runKey: string;
  calls: Array<{ call_id: string; tool_name: string; arguments: Record<string, unknown> }>;
  resolved?: "approved" | "rejected";
};

const TOOL_LABELS: Record<string, string> = {
  job_search: "搜索岗位",
  resume_profile: "读取简历",
  resume_optimization_report: "读取简历优化报告",
  application_list: "读取投递记录",
  knowledge_search: "检索知识库",
  news_search: "搜索新闻",
  memory_search: "回忆长期记忆",
  remember_fact: "写入长期记忆",
  save_job: "收藏岗位",
  update_application_status: "更新投递状态",
  manage_scheduled_task: "管理定时任务",
};

const STATUS_STYLE: Record<ToolActivity["status"], string> = {
  running: "border-blue-200 bg-blue-50 text-blue-700",
  completed: "border-emerald-200 bg-emerald-50 text-emerald-700",
  failed: "border-rose-200 bg-rose-50 text-rose-700",
  rejected: "border-amber-200 bg-amber-50 text-amber-700",
};

const STATUS_TEXT: Record<ToolActivity["status"], string> = {
  running: "执行中",
  completed: "完成",
  failed: "失败",
  rejected: "已拒绝",
};

export function toolLabel(name: string) {
  return TOOL_LABELS[name] ?? name;
}

function argumentPreview(args?: Record<string, unknown>) {
  if (!args) {
    return "";
  }
  return Object.entries(args)
    .filter(([, value]) => value !== null && value !== undefined && value !== "")
    .map(([key, value]) => `${key}=${Array.isArray(value) ? value.join("/") : String(value)}`)
    .join(" · ")
    .slice(0, 120);
}

function resultPreview(activity: ToolActivity) {
  if (activity.errorCode) {
    return activity.errorCode;
  }
  const summary = activity.summary ?? {};
  for (const key of ["jobs_count", "items_count", "hits_count", "result_count"]) {
    if (typeof summary[key] === "number") {
      return `${summary[key]} 条结果`;
    }
  }
  return "";
}

export function ToolActivityList({ activities }: { activities?: ToolActivity[] }) {
  if (!activities?.length) {
    return null;
  }
  return (
    <ol aria-label="工具调用" className="mb-3 space-y-1.5">
      {activities.map((activity) => (
        <li
          className={`flex flex-wrap items-center gap-2 rounded-xl border px-3 py-1.5 text-xs ${STATUS_STYLE[activity.status]}`}
          key={activity.callId}
        >
          <span className="font-medium">{toolLabel(activity.toolName)}</span>
          <span className="opacity-70">{STATUS_TEXT[activity.status]}</span>
          {argumentPreview(activity.arguments) ? <span className="truncate opacity-70">{argumentPreview(activity.arguments)}</span> : null}
          {resultPreview(activity) ? <span className="ml-auto opacity-80">{resultPreview(activity)}</span> : null}
          {typeof activity.durationMs === "number" ? <span className="opacity-60">{activity.durationMs}ms</span> : null}
        </li>
      ))}
    </ol>
  );
}

type ApprovalCardProps = {
  approval: PendingApproval;
  disabled?: boolean;
  onDecide: (approved: boolean) => void;
};

export function ApprovalCard({ approval, disabled, onDecide }: ApprovalCardProps) {
  return (
    <div className="mt-3 rounded-2xl border border-amber-200 bg-amber-50 px-4 py-3 text-sm" role="group" aria-label="待审批操作">
      <div className="font-medium text-amber-900">需要你确认的操作</div>
      <ul className="mt-2 space-y-1 text-amber-800">
        {approval.calls.map((call) => (
          <li key={call.call_id}>
            <span className="font-medium">{toolLabel(call.tool_name)}</span>
            <span className="ml-2 text-xs opacity-80">{argumentPreview(call.arguments)}</span>
          </li>
        ))}
      </ul>
      {approval.resolved ? (
        <div className="mt-2 text-xs text-amber-700">{approval.resolved === "approved" ? "已批准" : "已拒绝"}</div>
      ) : (
        <div className="mt-3 flex gap-2">
          <button className="rounded-full bg-slate-900 px-4 py-1.5 text-xs font-medium text-white disabled:opacity-50" disabled={disabled} onClick={() => onDecide(true)} type="button">
            批准执行
          </button>
          <button className="rounded-full border border-slate-300 bg-white px-4 py-1.5 text-xs font-medium text-slate-700 disabled:opacity-50" disabled={disabled} onClick={() => onDecide(false)} type="button">
            拒绝
          </button>
        </div>
      )}
    </div>
  );
}
