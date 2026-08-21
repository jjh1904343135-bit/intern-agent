import React from "react";
import { fireEvent, render, screen } from "@testing-library/react";

import { AgentTrace } from "@/components/agent-trace";

describe("AgentTrace", () => {
  it("keeps agent events collapsed by default and expands on demand", () => {
    render(
      React.createElement(AgentTrace, {
        events: [
          { sequence: 1, type: "model", component: "chat_agent", status: "completed", durationMs: 21 },
          { sequence: 2, type: "tool_call", component: "chat_agent", status: "completed", toolName: "job_search" },
        ],
      }),
    );

    expect(screen.getByText("Agent Trace")).toBeInTheDocument();
    expect(screen.queryByText("tool: job_search")).not.toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "展开运行轨迹" }));

    expect(screen.getByText("tool: job_search")).toBeInTheDocument();
    expect(screen.getAllByText("component: chat_agent")).toHaveLength(2);
    expect(screen.getByRole("button", { name: "收起运行轨迹" })).toBeInTheDocument();
  });
});
