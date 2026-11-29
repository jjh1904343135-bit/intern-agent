"use client";

import { useCallback, useEffect, useRef, useState } from "react";

import { ChatComposer } from "@/components/chat-composer";
import { type PendingApproval, type ToolActivity } from "@/components/agent-activity";
import { type AgentTraceEvent } from "@/components/agent-trace";
import { ChatMessageList, type ChatKnowledgeReference, type ChatMessage, type ChatRecommendation, type ChatSuggestedAction } from "@/components/chat-message-list";
import { PageShell } from "@/components/page-shell";
import { ScheduledTaskPanel, type ScheduledTaskItem, type TaskInboxItem } from "@/components/scheduled-task-panel";
import { SessionSidebar, type SidebarSession } from "@/components/session-sidebar";
import { TelegramBindCard, type TelegramBindPayload, type TelegramBindStatus } from "@/components/telegram-bind-card";
import { apiRequest, postSseStream, type ApiEnvelope } from "@/lib/api";

const examples = [
  "帮我找产品实习，并给我下一步行动。",
  "帮我看简历最大的三个风险。",
  "根据我的投递情况，安排未来 7 天计划。",
  "围绕我的项目经历，准备一轮面试追问。",
];

type ChatAction = "send" | "regenerate" | "continue";

// 后端 SSE metadata 是前端展示真实 Runtime 步骤、RAG 引用和定时任务状态的唯一入口。
type StreamPayload = {
  type?: string;
  conversation_id?: string;
  message_id?: string;
  role?: "assistant";
  content_delta?: string;
  full_content?: string;
  message?: string;
  // Agent 事件
  call_id?: string;
  tool_name?: string;
  arguments?: Record<string, unknown>;
  status?: string;
  error_code?: string | null;
  duration_ms?: number | null;
  summary?: Record<string, unknown>;
  run_key?: string;
  calls?: PendingApproval["calls"];
  metadata?: {
    model?: string;
    provider?: string;
    source?: string;
    status?: string;
    action?: ChatAction;
    interrupted?: boolean;
    runtime_trace?: {
      run_key?: string;
      status?: string;
      finish_reason?: string | null;
      steps?: Array<{
        sequence: number;
        component: string;
        kind: string;
        status: string;
        tool_name?: string | null;
        duration_ms?: number | null;
        error_code?: string | null;
      }>;
    };
    recommendations?: ChatRecommendation[];
    suggested_actions?: ChatSuggestedAction[];
    scheduled_task_action?: string;
    scheduled_task_id?: string;
    schedule_summary?: string;
    next_run_at?: string;
    task_inbox_id?: string | null;
    fallback_notice?: string | null;
    knowledge_references?: {
      count?: number;
      source?: string | null;
      items?: ChatKnowledgeReference[];
    };
    tools?: string[];
    pending_approval?: { run_key: string; calls: PendingApproval["calls"] };
    guardrail?: { violations: string[]; corrected: boolean };
    first_token_latency_ms?: number | null;
  };
};

type StoredChatMessage = {
  id?: string;
  role: "user" | "assistant" | "system";
  content: string;
  metadata?: StreamPayload["metadata"];
};

type ChatSessionSummary = {
  session_id: string;
  title: string;
  preview: string;
  summary?: string;
  last_question?: string;
  completion?: string;
  message_count: number;
  updated_at?: string | null;
};

type ChatSessionListPayload = {
  total: number;
  sessions: ChatSessionSummary[];
};

type ChatSessionDetailPayload = {
  session_id: string;
  messages: StoredChatMessage[];
};

type TelegramBindResponse = {
  code: string;
  command: string;
  expires_at: string;
  ttl_minutes: number;
};

type TelegramStatusResponse = TelegramBindStatus;

type ScheduledTasksPayload = {
  total: number;
  items: ScheduledTaskItem[];
};

type TaskInboxPayload = {
  total: number;
  items: TaskInboxItem[];
};

function makeMessageId(prefix: string) {
  if (typeof crypto !== "undefined" && "randomUUID" in crypto) {
    return `${prefix}-${crypto.randomUUID()}`;
  }
  return `${prefix}-${Date.now()}`;
}

function metaLabel(metadata?: StreamPayload["metadata"]) {
  if (!metadata) {
    return "agent";
  }
  if (metadata.interrupted) {
    return "已停止";
  }
  if (metadata.status === "fallback" && metadata.fallback_notice) {
    return `fallback：${metadata.fallback_notice}`;
  }
  const parts = [metadata.model ?? metadata.source ?? metadata.provider ?? "agent"];
  if (metadata.knowledge_references?.count) {
    parts.push(`${metadata.knowledge_references.count} 条知识参考`);
  }
  if (typeof metadata.first_token_latency_ms === "number") {
    parts.push(`首字 ${(metadata.first_token_latency_ms / 1000).toFixed(1)}s`);
  }
  if (metadata.guardrail?.corrected) {
    parts.push("已自动纠正");
  }
  return parts.join(" · ");
}

function agentTraceFromMetadata(metadata?: StreamPayload["metadata"]): AgentTraceEvent[] | undefined {
  const steps = metadata?.runtime_trace?.steps;
  if (!steps?.length) {
    return undefined;
  }
  return steps.map((step) => ({
    sequence: step.sequence,
    type: step.kind,
    component: step.component,
    status: step.status,
    toolName: step.tool_name,
    durationMs: step.duration_ms,
    errorCode: step.error_code,
  }));
}

function toChatMessages(messages: StoredChatMessage[]): ChatMessage[] {
  return messages.map((message, index) => ({
    id: message.id ?? `${message.role}-${index}`,
    role: message.role,
    content: message.content,
    meta: message.role === "assistant" ? metaLabel(message.metadata) : undefined,
    interrupted: Boolean(message.metadata?.interrupted),
    recommendations: message.metadata?.recommendations,
    suggestedActions: message.metadata?.suggested_actions,
    knowledgeReferences: message.metadata?.knowledge_references?.items,
    agentTrace: message.role === "assistant" ? agentTraceFromMetadata(message.metadata) : undefined,
    pendingApproval:
      message.role === "assistant" && message.metadata?.status === "awaiting_approval" && message.metadata.pending_approval
        ? { runKey: message.metadata.pending_approval.run_key, calls: message.metadata.pending_approval.calls }
        : undefined,
  }));
}

function toSidebarSession(session: ChatSessionSummary): SidebarSession {
  const updated = session.updated_at ? new Date(session.updated_at).toLocaleString("zh-CN", { month: "2-digit", day: "2-digit", hour: "2-digit", minute: "2-digit" }) : "最近更新";
  return {
    id: session.session_id,
    title: session.title || "新对话",
    subtitle: `${session.completion ?? `${session.message_count} 条消息`} · ${updated}`,
    preview: session.summary || session.preview,
    summary: session.summary,
    lastQuestion: session.last_question,
    completion: session.completion,
  };
}

export default function ChatPage() {
  const [input, setInput] = useState("");
  const [messages, setMessages] = useState<ChatMessage[]>([]);
  const [sessions, setSessions] = useState<ChatSessionSummary[]>([]);
  const [sessionId, setSessionId] = useState<string | null>(null);
  const [isStreaming, setIsStreaming] = useState(false);
  const [loadingSessions, setLoadingSessions] = useState(true);
  const [loadingScheduledTasks, setLoadingScheduledTasks] = useState(true);
  const [loadingTelegramStatus, setLoadingTelegramStatus] = useState(true);
  const [scheduledTasks, setScheduledTasks] = useState<ScheduledTaskItem[]>([]);
  const [taskInbox, setTaskInbox] = useState<TaskInboxItem[]>([]);
  const [telegramStatus, setTelegramStatus] = useState<TelegramBindStatus | null>(null);
  const [error, setError] = useState("");
  const abortRef = useRef<AbortController | null>(null);

  function upsertAssistantMessage(id: string, updater: (message: ChatMessage) => ChatMessage) {
    setMessages((current) => {
      const index = current.findIndex((message) => message.id === id);
      if (index === -1) {
        return [...current, updater({ id, role: "assistant", content: "", streaming: true })];
      }
      return current.map((message) => (message.id === id ? updater(message) : message));
    });
  }

  const loadSessions = useCallback(async () => {
    setLoadingSessions(true);
    try {
      const response = await apiRequest<ApiEnvelope<ChatSessionListPayload>>("/api/v1/chat/sessions", { auth: true });
      setSessions(response.data.sessions);
    } catch (requestError) {
      setError(requestError instanceof Error ? requestError.message : "会话列表加载失败");
    } finally {
      setLoadingSessions(false);
    }
  }, []);

  const loadSessionDetail = useCallback(async (targetSessionId: string) => {
    setError("");
    try {
      const response = await apiRequest<ApiEnvelope<ChatSessionDetailPayload>>(`/api/v1/chat/sessions/${targetSessionId}`, { auth: true });
      setSessionId(response.data.session_id);
      setMessages(toChatMessages(response.data.messages));
    } catch (requestError) {
      setError(requestError instanceof Error ? requestError.message : "会话加载失败");
    }
  }, []);

  const loadScheduledTasks = useCallback(async () => {
    setLoadingScheduledTasks(true);
    try {
      const [tasksResponse, inboxResponse] = await Promise.all([
        apiRequest<ApiEnvelope<ScheduledTasksPayload>>("/api/v1/scheduled-tasks", { auth: true }),
        apiRequest<ApiEnvelope<TaskInboxPayload>>("/api/v1/task-inbox", { auth: true }),
      ]);
      setScheduledTasks(tasksResponse.data.items);
      setTaskInbox(inboxResponse.data.items);
    } catch (requestError) {
      setError(requestError instanceof Error ? requestError.message : "定时任务加载失败");
    } finally {
      setLoadingScheduledTasks(false);
    }
  }, []);

  const loadTelegramStatus = useCallback(async () => {
    setLoadingTelegramStatus(true);
    try {
      const response = await apiRequest<ApiEnvelope<TelegramStatusResponse>>("/api/v1/telegram/status", { auth: true });
      setTelegramStatus(response.data);
    } catch (requestError) {
      setError(requestError instanceof Error ? requestError.message : "Telegram 状态加载失败");
    } finally {
      setLoadingTelegramStatus(false);
    }
  }, []);

  useEffect(() => {
    void loadSessions();
    void loadScheduledTasks();
    void loadTelegramStatus();
  }, [loadScheduledTasks, loadSessions, loadTelegramStatus]);

  function newSession() {
    if (isStreaming) {
      return;
    }
    setSessionId(null);
    setMessages([]);
    setInput("");
    setError("");
  }

  async function copyMessage(content: string) {
    if (typeof navigator !== "undefined" && navigator.clipboard) {
      await navigator.clipboard.writeText(content);
    }
  }

  function prepareExistingAssistant(action: Exclude<ChatAction, "send">) {
    setMessages((current) => {
      const index = [...current].reverse().findIndex((message) => message.role === "assistant");
      if (index === -1) {
        return current;
      }
      const realIndex = current.length - 1 - index;
      return current.map((message, itemIndex) => {
        if (itemIndex !== realIndex) {
          return message;
        }
        if (action === "regenerate") {
          return { ...message, content: "", meta: "重新生成中", streaming: true, interrupted: false, recommendations: undefined };
        }
        return { ...message, meta: "继续生成中", streaming: true, interrupted: false };
      });
    });
  }

  // 处理 /chat/stream 与 /chat/runs/{run_key}/resume 共用的 SSE 事件。
  function handleStreamEvent(payload: unknown) {
    const event = payload as StreamPayload;
    const messageId = event.message_id || makeMessageId("assistant");
    if (event.conversation_id) {
      setSessionId(event.conversation_id);
    }

    if (event.type === "start") {
      upsertAssistantMessage(messageId, (message) => ({ ...message, meta: metaLabel(event.metadata), streaming: true, interrupted: false }));
      return;
    }

    if (event.type === "delta") {
      upsertAssistantMessage(messageId, (message) => ({ ...message, content: `${message.content}${event.content_delta ?? ""}`, streaming: true }));
      return;
    }

    if (event.type === "retract") {
      // 输出护栏判定刚才的内容不可信（声称完成了没执行的操作），清空后由纠正轮重新输出。
      upsertAssistantMessage(messageId, (message) => ({ ...message, content: "", meta: "正在纠正回答…" }));
      return;
    }

    if (event.type === "tool_call" && event.call_id && event.tool_name) {
      const activity: ToolActivity = {
        callId: event.call_id,
        toolName: event.tool_name,
        arguments: event.arguments,
        status: event.status === "rejected" ? "rejected" : "running",
      };
      upsertAssistantMessage(messageId, (message) => ({
        ...message,
        toolActivities: [...(message.toolActivities ?? []).filter((item) => item.callId !== activity.callId), activity],
      }));
      return;
    }

    if (event.type === "tool_result" && event.call_id) {
      upsertAssistantMessage(messageId, (message) => ({
        ...message,
        toolActivities: (message.toolActivities ?? []).map((item) =>
          item.callId === event.call_id
            ? {
                ...item,
                status: event.status === "completed" ? "completed" : event.status === "rejected" ? "rejected" : "failed",
                errorCode: event.error_code,
                durationMs: event.duration_ms,
                summary: event.summary,
              }
            : item,
        ),
      }));
      if (event.tool_name === "manage_scheduled_task" && event.status === "completed") {
        void loadScheduledTasks();
      }
      return;
    }

    if (event.type === "approval_required" && event.run_key && event.calls) {
      const approval: PendingApproval = { runKey: event.run_key, calls: event.calls };
      upsertAssistantMessage(messageId, (message) => ({ ...message, pendingApproval: approval }));
      return;
    }

    if (event.type === "end") {
      upsertAssistantMessage(messageId, (message) => ({
        ...message,
        content: event.full_content ?? message.content,
        meta: metaLabel(event.metadata),
        streaming: false,
        interrupted: Boolean(event.metadata?.interrupted),
        recommendations: event.metadata?.recommendations ?? message.recommendations,
        suggestedActions: event.metadata?.suggested_actions ?? message.suggestedActions,
        knowledgeReferences: event.metadata?.knowledge_references?.items ?? message.knowledgeReferences,
        agentTrace: agentTraceFromMetadata(event.metadata) ?? message.agentTrace,
      }));
      void loadSessions();
      return;
    }

    if (event.type === "error") {
      setError(event.message ?? "生成失败");
      setMessages((current) => current.map((message) => (message.streaming ? { ...message, streaming: false, meta: "生成失败" } : message)));
    }
  }

  async function decideApproval(messageId: string, approved: boolean) {
    const target = messages.find((message) => message.id === messageId);
    const approval = target?.pendingApproval;
    if (!approval || approval.resolved || isStreaming) {
      return;
    }
    setMessages((current) =>
      current.map((message) =>
        message.id === messageId && message.pendingApproval
          ? { ...message, pendingApproval: { ...message.pendingApproval, resolved: approved ? "approved" : "rejected" }, streaming: true }
          : message,
      ),
    );
    const controller = new AbortController();
    abortRef.current = controller;
    setIsStreaming(true);
    setError("");
    try {
      await postSseStream(
        `/api/v1/chat/runs/${approval.runKey}/resume`,
        { decisions: approval.calls.map((call) => ({ call_id: call.call_id, approved })) },
        handleStreamEvent,
        { signal: controller.signal },
      );
    } catch (requestError) {
      if (!controller.signal.aborted) {
        setError(requestError instanceof Error ? requestError.message : "审批提交失败");
      }
    } finally {
      setIsStreaming(false);
      abortRef.current = null;
    }
  }

  async function sendMessage(text = input, action: ChatAction = "send") {
    const trimmed = text.trim();
    if ((action === "send" && !trimmed) || isStreaming) {
      return;
    }
    if (action !== "send" && !sessionId) {
      setError("当前还没有可继续的会话");
      return;
    }

    const controller = new AbortController();
    abortRef.current = controller;
    setIsStreaming(true);
    setError("");
    if (action === "send") {
      setInput("");
      setMessages((current) => [...current, { id: makeMessageId("user"), role: "user", content: trimmed }]);
    } else {
      prepareExistingAssistant(action);
    }

    try {
      await postSseStream(
        "/api/v1/chat/stream",
        { message: action === "send" ? trimmed : "", session_id: sessionId ?? "", action },
        handleStreamEvent,
        { signal: controller.signal },
      );
    } catch (requestError) {
      if (controller.signal.aborted) {
        setMessages((current) => current.map((message) => (message.streaming ? { ...message, streaming: false, interrupted: true, meta: "已停止" } : message)));
        return;
      }
      setError(requestError instanceof Error ? requestError.message : "对话请求失败");
      setMessages((current) => current.map((message) => (message.streaming ? { ...message, streaming: false, meta: "生成失败" } : message)));
    } finally {
      setIsStreaming(false);
      abortRef.current = null;
    }
  }

  function stopStreaming() {
    abortRef.current?.abort();
    setIsStreaming(false);
  }

  async function createTelegramBindCode(): Promise<TelegramBindPayload> {
    const response = await apiRequest<ApiEnvelope<TelegramBindResponse>>("/api/v1/telegram/bind-code", {
      method: "POST",
      auth: true,
    });
    return response.data;
  }

  async function updateScheduledTaskStatus(taskId: string, status: "enabled" | "paused" | "cancelled") {
    try {
      await apiRequest<ApiEnvelope<ScheduledTaskItem>>(`/api/v1/scheduled-tasks/${taskId}`, {
        method: "PATCH",
        auth: true,
        body: JSON.stringify({ status }),
      });
      await loadScheduledTasks();
    } catch (requestError) {
      setError(requestError instanceof Error ? requestError.message : "任务状态更新失败");
    }
  }

  async function markInboxRead(inboxId: string) {
    try {
      await apiRequest<ApiEnvelope<TaskInboxItem>>(`/api/v1/task-inbox/${inboxId}/read`, {
        method: "PATCH",
        auth: true,
      });
      await loadScheduledTasks();
    } catch (requestError) {
      setError(requestError instanceof Error ? requestError.message : "收件箱状态更新失败");
    }
  }

  return (
    <PageShell className="max-w-none gap-0 px-0 py-0">
      <div className="flex min-h-[calc(100vh-80px)] w-full bg-slate-50">
        <SessionSidebar
          activeSessionId={sessionId}
          createLabel="新对话"
          emptyText={loadingSessions ? "正在读取会话..." : "暂无历史会话"}
          onCreate={newSession}
          onSelect={(targetSessionId) => void loadSessionDetail(targetSessionId)}
          sessions={sessions.map(toSidebarSession)}
          title="AI 会话"
          footer={
            <div>
              {/* 任务面板和 Telegram 绑定都挂在 AI 会话侧栏；它们复用同一个 ChatService 后端。 */}
              <ScheduledTaskPanel
                inbox={taskInbox}
                loading={loadingScheduledTasks}
                onMarkRead={(inboxId) => void markInboxRead(inboxId)}
                onRefresh={() => void loadScheduledTasks()}
                onUpdateStatus={(taskId, status) => void updateScheduledTaskStatus(taskId, status)}
                tasks={scheduledTasks}
              />
              <TelegramBindCard
                loadingStatus={loadingTelegramStatus}
                onCreateBindCode={createTelegramBindCode}
                status={telegramStatus}
              />
            </div>
          }
        />

        <div className="mx-auto flex min-h-[calc(100vh-80px)] w-full max-w-4xl flex-col">
          <div className="px-4 py-5 text-center">
            <h1 className="text-lg font-semibold tracking-tight text-slate-950">青程 AI 助手</h1>
          </div>

          {error ? <div className="mx-auto w-full max-w-3xl rounded-2xl bg-rose-50 px-4 py-3 text-sm text-rose-600">{error}</div> : null}

          <ChatMessageList
            enableContinue
            examples={examples}
            messages={messages}
            onContinue={() => void sendMessage("", "continue")}
            onCopy={(content) => void copyMessage(content)}
            onExampleClick={setInput}
            onRegenerate={() => void sendMessage("", "regenerate")}
            onApprovalDecision={(messageId, approved) => void decideApproval(messageId, approved)}
            approvalDisabled={isStreaming}
            title="今天想解决什么求职问题？"
          />

          <div className="fixed inset-x-0 bottom-0 z-20 border-t border-slate-100 bg-slate-50/90 px-4 py-4 backdrop-blur lg:left-72">
            <ChatComposer
              disabled={false}
              isStreaming={isStreaming}
              onChange={setInput}
              onStop={stopStreaming}
              onSubmit={() => void sendMessage()}
              placeholder="输入你的求职问题，青程 AI 会边生成边回答。"
              value={input}
            />
          </div>
        </div>
      </div>
    </PageShell>
  );
}
