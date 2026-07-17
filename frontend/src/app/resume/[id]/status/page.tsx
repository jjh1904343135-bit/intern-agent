"use client";

import Link from "next/link";
import { useParams } from "next/navigation";
import { useEffect, useRef, useState } from "react";

import { EmptyState } from "@/components/empty-state";
import { PageShell } from "@/components/page-shell";
import { ResumeProgressTimeline, type ResumeProgress } from "@/components/resume-progress-timeline";
import { ResumeOptimizationCard, type ResumeOptimizationReport } from "@/components/resume-optimization-card";
import { ResumeScoreCard, type ResumeScore } from "@/components/resume-score-card";
import { StatusPill } from "@/components/status-pill";
import { SurfaceCard } from "@/components/surface-card";
import { apiJson, apiRequest, type ApiEnvelope } from "@/lib/api";
import { formatStatusLabel } from "@/lib/format";

type ResumeStatusPayload = {
  resume_id: string;
  parse_status: string;
  file_name: string;
  parsed_content: {
    summary?: string;
    skills?: string[];
  } | null;
  parse_error: string | null;
  score: ResumeScore | null;
  progress: ResumeProgress;
};

export default function ResumeStatusPage() {
  const params = useParams<{ id: string }>();
  const timerRef = useRef<number | null>(null);
  const [payload, setPayload] = useState<ResumeStatusPayload | null>(null);
  const [targetRole, setTargetRole] = useState("AI Agent 工程师实习生");
  const [optimization, setOptimization] = useState<ResumeOptimizationReport | null>(null);
  const [optimizing, setOptimizing] = useState(false);
  const [error, setError] = useState("");

  useEffect(() => {
    async function fetchLatestOptimization() {
      try {
        const latest = await apiRequest<ApiEnvelope<ResumeOptimizationReport | null>>(`/api/v1/resume/${params.id}/optimizations/latest`, { auth: true });
        if (latest.data) {
          setOptimization(latest.data);
        }
      } catch {
        // 优化报告是增强能力，读取失败不影响简历主状态。
      }
    }

    async function fetchStatus() {
      try {
        const response = await apiRequest<ApiEnvelope<ResumeStatusPayload>>(`/api/v1/resume/${params.id}/status`, { auth: true });
        setPayload(response.data);
        if (response.data.parse_status === "done") {
          void fetchLatestOptimization();
        }
        if (["done", "failed"].includes(response.data.parse_status) && timerRef.current) {
          window.clearInterval(timerRef.current);
        }
      } catch (requestError) {
        setError(requestError instanceof Error ? requestError.message : "状态查询失败");
      }
    }

    void fetchStatus();
    timerRef.current = window.setInterval(() => {
      void fetchStatus();
    }, 2000);

    return () => {
      if (timerRef.current) {
        window.clearInterval(timerRef.current);
      }
    };
  }, [params.id]);

  async function handleOptimize() {
    setOptimizing(true);
    setError("");
    try {
      const response = await apiJson<ApiEnvelope<ResumeOptimizationReport>>(
        `/api/v1/resume/${params.id}/optimize`,
        { target_role: targetRole || "目标岗位", force: true },
        true,
      );
      setOptimization(response.data);
    } catch (requestError) {
      setError(requestError instanceof Error ? requestError.message : "简历优化失败");
    } finally {
      setOptimizing(false);
    }
  }

  if (!payload && !error) {
    return (
      <PageShell>
        <SurfaceCard>
          <div className="flex items-center gap-3 text-sm text-slate-500">
            <StatusPill>解析中</StatusPill>
            正在读取简历评分报告...
          </div>
        </SurfaceCard>
      </PageShell>
    );
  }

  if (!payload) {
    return (
      <PageShell>
        <SurfaceCard>
          <EmptyState
            actions={[{ href: "/resume/upload", label: "重新上传" }, { href: "/", label: "回到工作台", tone: "secondary" }]}
            description={error || "稍后再试，或回到上传页重新提交。"}
            title="无法读取简历状态"
          />
        </SurfaceCard>
      </PageShell>
    );
  }

  return (
    <PageShell>
      <ResumeScoreCard
        fileName={payload.file_name}
        parseError={payload.parse_error}
        parseStatus={payload.parse_status}
        score={payload.score}
        skills={payload.parsed_content?.skills ?? []}
        summary={payload.parsed_content?.summary}
      />

      <ResumeProgressTimeline progress={payload.progress} />

      {payload.parse_status !== "done" ? (
        <SurfaceCard>
          <div className="flex flex-col gap-4 lg:flex-row lg:items-center lg:justify-between">
            <div>
              <p className="text-sm font-semibold text-slate-900">当前状态：{formatStatusLabel(payload.parse_status)}</p>
              <p className="mt-2 text-sm leading-7 text-slate-600">
                正在处理文件。页面会自动刷新，完成后会展示评分报告。
              </p>
            </div>
            <Link className="secondary-button w-fit" href="/resume/upload">
              返回上传页
            </Link>
          </div>
        </SurfaceCard>
      ) : (
        <SurfaceCard>
          <div className="grid gap-5 lg:grid-cols-[1fr_auto] lg:items-center">
            <div>
              <p className="text-sm font-semibold text-slate-900">评分已完成</p>
              <p className="mt-2 text-sm leading-7 text-slate-600">下一步可以看推荐岗位、让 AI 拆风险点，或按岗位练一轮面试。</p>
            </div>
            <div className="flex flex-wrap gap-3">
              <Link className="action-button" href="/jobs">
                看推荐岗位
              </Link>
              <Link className="secondary-button" href="/chat">
                让 AI 拆风险点
              </Link>
              <Link className="secondary-button" href="/interview/start">
                开始模拟面试
              </Link>
            </div>
          </div>
          <div className="mt-6 grid gap-3 rounded-[24px] border border-slate-200 bg-slate-50 p-4 lg:grid-cols-[1fr_auto]">
            <input
              className="rounded-2xl border border-slate-200 bg-white px-4 py-3 text-sm outline-none focus:border-blue-300"
              onChange={(event) => setTargetRole(event.target.value)}
              placeholder="输入目标岗位，例如 AI Agent 工程师实习生"
              value={targetRole}
            />
            <button className="action-button" disabled={optimizing} onClick={() => void handleOptimize()} type="button">
              {optimizing ? "优化中..." : "生成简历优化"}
            </button>
          </div>
        </SurfaceCard>
      )}

      {optimization ? <ResumeOptimizationCard report={optimization} /> : null}

      {error ? <p className="rounded-2xl border border-rose-100 bg-rose-50 px-4 py-3 text-sm text-rose-600">{error}</p> : null}
    </PageShell>
  );
}
