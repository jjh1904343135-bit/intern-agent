import { render, screen } from "@testing-library/react";

import { ResumeOptimizationCard } from "@/components/resume-optimization-card";

describe("ResumeOptimizationCard", () => {
  it("renders resume optimization evidence and interview handoff", () => {
    render(
      <ResumeOptimizationCard
        report={{
          optimization_id: "opt-1",
          source: "gemma4",
          status: "ready",
          target_profile: {
            title: "AI Agent 工程师实习生",
            company: "青程科技",
            core_capabilities: ["Python", "RAG", "Qdrant"],
            confidence: 0.91,
          },
          rewrite_suggestions: [
            {
              section: "projects",
              optimized_bullet: "基于 FastAPI、Qdrant 和 RAG 构建求职 Agent 闭环。",
              rationale: "把真实项目翻译成目标岗位语言。",
            },
          ],
          interview_handoff: {
            likely_followups: ["你如何评估 RAG 召回质量？"],
            risk_talk_tracks: ["如果被问指标，说明当前使用评测集而非生产流量。"],
            bullet_deep_dive: [],
          },
        }}
      />,
    );

    expect(screen.getByText("AI Agent 工程师实习生")).toBeInTheDocument();
    expect(screen.getByText("Python")).toBeInTheDocument();
    expect(screen.getByText("基于 FastAPI、Qdrant 和 RAG 构建求职 Agent 闭环。")).toBeInTheDocument();
    expect(screen.getByText("你如何评估 RAG 召回质量？")).toBeInTheDocument();
  });
});
