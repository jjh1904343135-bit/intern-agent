import { fireEvent, render, screen } from "@testing-library/react";

import { ChatMessageList } from "@/components/chat-message-list";

describe("Agent activity in chat", () => {
  it("renders live tool calls with status and result counts", () => {
    render(
      <ChatMessageList
        examples={[]}
        messages={[
          {
            id: "a1",
            role: "assistant",
            content: "岗位库暂无结果。",
            toolActivities: [
              { callId: "c1", toolName: "job_search", arguments: { keyword: "AI Agent", city: "上海" }, status: "completed", summary: { jobs_count: 0 }, durationMs: 42 },
              { callId: "c2", toolName: "remember_fact", status: "running" },
            ],
          },
        ]}
        onExampleClick={() => undefined}
        title="AI 助手"
      />,
    );

    expect(screen.getByText("搜索岗位")).toBeInTheDocument();
    expect(screen.getByText("0 条结果")).toBeInTheDocument();
    expect(screen.getByText("keyword=AI Agent · city=上海")).toBeInTheDocument();
    expect(screen.getByText("写入长期记忆")).toBeInTheDocument();
    expect(screen.getByText("执行中")).toBeInTheDocument();
  });

  it("asks for approval and reports the decision", () => {
    const onDecision = vi.fn();
    render(
      <ChatMessageList
        examples={[]}
        messages={[
          {
            id: "a2",
            role: "assistant",
            content: "这个操作需要你确认。",
            pendingApproval: {
              runKey: "chat-1",
              calls: [{ call_id: "w1", tool_name: "update_application_status", arguments: { application_id: "a", status: "closed" } }],
            },
          },
        ]}
        onApprovalDecision={onDecision}
        onExampleClick={() => undefined}
        title="AI 助手"
      />,
    );

    expect(screen.getByRole("group", { name: "待审批操作" })).toBeInTheDocument();
    expect(screen.getByText("更新投递状态")).toBeInTheDocument();
    fireEvent.click(screen.getByText("批准执行"));
    expect(onDecision).toHaveBeenCalledWith("a2", true);
  });

  it("shows the resolved state instead of buttons after a decision", () => {
    render(
      <ChatMessageList
        examples={[]}
        messages={[
          {
            id: "a3",
            role: "assistant",
            content: "ok",
            pendingApproval: { runKey: "r", calls: [{ call_id: "w1", tool_name: "save_job", arguments: {} }], resolved: "rejected" },
          },
        ]}
        onApprovalDecision={() => undefined}
        onExampleClick={() => undefined}
        title="AI 助手"
      />,
    );

    expect(screen.getByText("已拒绝")).toBeInTheDocument();
    expect(screen.queryByText("批准执行")).not.toBeInTheDocument();
  });
});
