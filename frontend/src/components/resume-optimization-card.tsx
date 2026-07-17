export type ResumeOptimizationReport = {
  optimization_id: string;
  input_health?: {
    status?: string;
    assumptions?: string[];
    gaps?: string[];
  };
  target_profile?: {
    title?: string;
    company?: string | null;
    core_capabilities?: string[];
    confidence?: number;
  };
  rewrite_suggestions?: Array<{
    section?: string;
    original_bullet?: string;
    optimized_bullet?: string;
    rationale?: string;
    confidence?: number;
    risk_level?: string;
  }>;
  quality_gate?: {
    p0_blockers?: string[];
    coverage_matrix?: Array<{
      capability?: string;
      resume_evidence?: string;
      status?: string;
    }>;
  };
  interview_handoff?: {
    likely_followups?: string[];
    risk_talk_tracks?: string[];
    bullet_deep_dive?: Array<{
      bullet?: string;
      skill_tag?: string;
      evidence?: string;
    }>;
  };
  source?: string;
  model?: string | null;
  status?: string;
};

function ListBlock({ title, items }: { title: string; items: string[] }) {
  if (!items.length) {
    return null;
  }
  return (
    <div>
      <p className="text-xs font-semibold text-slate-500">{title}</p>
      <div className="mt-2 grid gap-2 text-sm leading-6 text-slate-700">
        {items.slice(0, 4).map((item) => (
          <p key={item}>{item}</p>
        ))}
      </div>
    </div>
  );
}

export function ResumeOptimizationCard({ report }: { report: ResumeOptimizationReport }) {
  const target = report.target_profile;
  const handoff = report.interview_handoff;
  const rewrites = report.rewrite_suggestions ?? [];
  const blockers = report.quality_gate?.p0_blockers ?? [];

  return (
    <article className="rounded-[28px] border border-blue-100 bg-white px-5 py-5 shadow-[0_18px_45px_rgba(37,99,235,0.08)]">
      <div className="flex flex-col gap-2 sm:flex-row sm:items-start sm:justify-between">
        <div>
          <p className="text-xs font-semibold uppercase tracking-[0.28em] text-blue-500">Resume Optimization</p>
          <h2 className="mt-3 text-2xl font-semibold text-slate-950">{target?.title ?? "目标岗位优化"}</h2>
          <p className="mt-2 text-sm text-slate-500">
            {target?.company ? `${target.company} · ` : ""}
            置信度 {Math.round(Number(target?.confidence ?? 0) * 100)}%
          </p>
        </div>
        <span className="rounded-full bg-blue-50 px-3 py-1 text-xs font-semibold text-blue-700">
          {report.source ?? "unknown"} {report.status ? `· ${report.status}` : ""}
        </span>
      </div>

      {target?.core_capabilities?.length ? (
        <div className="mt-4 flex flex-wrap gap-2">
          {target.core_capabilities.slice(0, 8).map((item) => (
            <span className="rounded-full border border-blue-100 bg-blue-50 px-3 py-1 text-xs font-medium text-blue-700" key={item}>
              {item}
            </span>
          ))}
        </div>
      ) : null}

      {blockers.length ? (
        <div className="mt-5 rounded-2xl border border-rose-100 bg-rose-50 px-4 py-3 text-sm text-rose-700">
          {blockers.slice(0, 2).join("；")}
        </div>
      ) : null}

      <div className="mt-5 grid gap-4 lg:grid-cols-2">
        {rewrites.slice(0, 2).map((item) => (
          <div className="rounded-[22px] border border-slate-200 bg-slate-50 px-4 py-4" key={`${item.section}-${item.optimized_bullet}`}>
            <p className="text-xs font-semibold text-slate-500">建议改写</p>
            <p className="mt-2 text-sm leading-6 text-slate-950">{item.optimized_bullet}</p>
            {item.rationale ? <p className="mt-2 text-xs leading-5 text-slate-500">{item.rationale}</p> : null}
          </div>
        ))}
        <div className="rounded-[22px] border border-slate-200 bg-white px-4 py-4">
          <ListBlock title="面试追问准备" items={handoff?.likely_followups ?? []} />
        </div>
        <div className="rounded-[22px] border border-slate-200 bg-white px-4 py-4">
          <ListBlock title="风险补救话术" items={handoff?.risk_talk_tracks ?? []} />
        </div>
      </div>
    </article>
  );
}
