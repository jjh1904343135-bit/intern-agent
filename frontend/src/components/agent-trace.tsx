"use client";

import { useState } from "react";

import { StatusPill } from "@/components/status-pill";
export type AgentTraceEvent = {
  sequence?: number;
  type: string;
  component?: string;
  status?: string;
  toolName?: string | null;
  durationMs?: number | null;
  errorCode?: string | null;
};

type AgentTraceProps = {
  events: AgentTraceEvent[];
};

export function AgentTrace({ events }: AgentTraceProps) {
  const [expanded, setExpanded] = useState(false);

  return (
    <section className="rounded-[32px] border border-slate-200 bg-white p-6 shadow-[0_18px_50px_rgba(15,23,42,0.06)]">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div>
          <p className="text-xs font-semibold uppercase tracking-[0.35em] text-blue-600">Agent Trace</p>
          <h2 className="mt-2 font-display text-3xl text-slate-950">运行轨迹</h2>
        </div>
        <button className="secondary-button" onClick={() => setExpanded((value) => !value)} type="button">
          {expanded ? "收起运行轨迹" : "展开运行轨迹"}
        </button>
      </div>

      <p className="mt-4 text-sm leading-7 text-slate-600">
        这里仅展示后端实际记录的模型、工具和确定性工作流步骤，不推测未发生的 Agent 调用。
      </p>

      {expanded ? (
        <div className="mt-6 grid gap-3 text-sm">
          {events.length === 0 ? (
            <p className="rounded-[24px] border border-slate-200 bg-slate-50 px-4 py-4 text-slate-500">暂无轨迹，提交问题后会自动记录。</p>
          ) : (
            events.map((item, index) => (
              <article key={`${item.type}-${index}`} className="rounded-[24px] border border-slate-200 bg-slate-50 px-4 py-4">
                <div className="flex flex-wrap items-center gap-2">
                  {item.sequence ? <span className="text-slate-400">#{item.sequence}</span> : null}
                  <StatusPill>{item.type}</StatusPill>
                  {item.component ? <span className="text-slate-500">component: {item.component}</span> : null}
                  {item.status ? <span className="text-slate-500">status: {item.status}</span> : null}
                </div>
                <p className="mt-3 leading-6 text-slate-600">
                  {item.toolName ? `tool: ${item.toolName}` : "无工具调用"}
                  {typeof item.durationMs === "number" ? ` · ${item.durationMs} ms` : ""}
                  {item.errorCode ? ` · error: ${item.errorCode}` : ""}
                </p>
              </article>
            ))
          )}
        </div>
      ) : null}
    </section>
  );
}
