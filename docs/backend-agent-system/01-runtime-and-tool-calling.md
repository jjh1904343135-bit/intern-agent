# 01. Runtime（运行时）、Payload（载荷）与工具调用

本文解释项目最核心的代码：模型怎样提出工具调用、后端怎样执行、结果怎样回到下一轮、循环在哪里终止。主要源码：

- [contracts.py](../../backend/app/agent_runtime/contracts.py)
- [runtime.py](../../backend/app/agent_runtime/runtime.py)
- [tools.py](../../backend/app/agent_runtime/tools.py)
- [tracing.py](../../backend/app/agent_runtime/tracing.py)
- [providers](../../backend/app/agent_runtime/providers)
- [chat/agent.py](../../backend/app/features/chat/agent.py)

## 1. 为什么需要统一 Runtime（运行时）

如果每个业务 Service（服务）直接调用模型，会很快出现五套不同实现：消息格式不同、工具错误处理不同、Schema（结构约束）不同、Fallback（降级）不同、Trace（运行轨迹）也不同。统一 Runtime 解决的是执行协议，不是给所有类加 Agent 名字。

业务只提交 `RuntimeRequest`，唯一入口是：

```python
result = await AgentRuntime(provider=provider).execute(
    request,
    tool_executor=execute_tool,
)
```

Runtime（运行时）只保留两种模式：

| 模式 | 是否有工具 | 模型回合 | 使用场景 |
| --- | --- | --- | --- |
| `agent` | 只读工具 | 最多多轮 | `ChatAgent` |
| `model_task` | 禁止工具 | 一轮 | 简历、面试评估、通知、Reflection（反思）、RAG 查询改写 |

Interview State Machine（面试状态机）不属于 Runtime 模式。状态机由 `InterviewWorkflow` 与 `engine.py` 管理，模型只执行其中一个结构化任务。

## 2. 核心数据契约

### 2.1 RuntimeRequest（运行请求）

```python
@dataclass(frozen=True)
class RuntimeRequest:
    run_key: str
    request_id: str
    workflow: str
    component: str
    assistant_type: str
    mode: Literal["agent", "model_task"]
    messages: tuple[AgentMessage, ...]
    tools: tuple[ToolSpec, ...] = ()
    response_schema: dict | None = None
    policy: RuntimePolicy = RuntimePolicy()
    recorder: RuntimeRecorder | None = None
    model_options: dict = field(default_factory=dict)
```

字段分为四组：

- 定位：`run_key/request_id/workflow/component/assistant_type`；
- 执行：`mode/messages/tools/response_schema`；
- 安全：`policy`；
- 可观测性：`recorder`。

`run_key` 是整个工作流的一次运行身份；`request_id` 关联入口请求；`component` 表示当前步骤，如 `chat_agent` 或 `resume_scoring_task`。Reflection（反思）复用同一个工作流 run，而不是再建一条互不关联的 run。

### 2.2 Message（消息）、Turn（模型回合）与 ToolCall（工具调用）

```python
AgentMessage(
    role="tool",
    name="job_search",
    tool_call_id="call-2",
    content="{...}",
)

ToolCall(
    id="call-2",
    name="job_search",
    arguments={"city": "北京", "keyword": "Python 实习"},
)

ModelTurn(
    content="",
    tool_calls=(call,),
    finish_reason="tool_calls",
)
```

`ModelTurn` 是 Provider（模型供应器）归一化后的单轮结果。Runtime 不需要知道上游是 OpenAI Compatible（OpenAI 兼容协议）还是 JSON Action Protocol（JSON 行动协议）。

### 2.3 ToolObservation（工具观察）为什么必须用 call_id

```python
ToolObservation(
    call_id="call-2",
    tool_name="job_search",
    status="completed",
    model_content='{"jobs":[...]}',
    safe_summary={"jobs_count": 5, "source": "database"},
)
```

工具名不是一次调用的身份。模型可以连续两次调用 `job_search`，第一次查北京、第二次查上海。如果只使用 `tool_results[tool_name]`，后一次会覆盖前一次。当前实现以 `call_id` 保存每次观察，并提供：

```python
result.observations.all("job_search")
result.observations.latest("job_search")
result.observations.latest_payloads()  # 仅供需要“每工具最新结果”的响应层
```

模型回灌也携带 `tool_call_id`，这样 Provider 能把工具结果关联到正确动作。

## 3. Payload（载荷）的完整变化

假设用户输入“查北京 Java 实习”。

### 3.1 HTTP Payload（HTTP 载荷）

```json
{
  "message": "查北京 Java 实习",
  "session_id": null,
  "action": "send"
}
```

Router（接口）使用 Pydantic API Model（接口模型）校验后，单独传入可信的认证 `user_id`。模型不能从请求正文伪造用户身份。

### 3.2 Runtime Payload（运行载荷）

```python
RuntimeRequest(
    run_key="chat-...",
    workflow="chat",
    component="chat_agent",
    mode="agent",
    messages=(system_message, user_message),
    tools=(resume_profile_spec, job_search_spec),
    policy=RuntimePolicy(max_model_rounds=4, max_tool_calls=6),
)
```

`ChatRoutePolicy` 只把当前意图允许的工具放进 `tools`，不是把全局工具全部给模型。

### 3.3 OpenAI Compatible Payload（OpenAI 兼容载荷）

```json
{
  "model": "qwen-plus",
  "messages": [
    {"role": "system", "content": "..."},
    {"role": "user", "content": "..."}
  ],
  "tools": [
    {
      "type": "function",
      "function": {
        "name": "job_search",
        "description": "根据岗位关键词、城市、经验和技能检索公开岗位。",
        "parameters": {
          "type": "object",
          "properties": {
            "keyword": {"type": ["string", "null"]},
            "city": {"type": ["string", "null"]}
          },
          "additionalProperties": false
        }
      }
    }
  ],
  "tool_choice": "auto",
  "stream": false
}
```

模型只返回“建议调用”。它没有 Python 函数句柄、数据库 Session（会话）或网络凭据。

### 3.4 Model Action Payload（模型行动载荷）

原生工具调用会被解析为：

```json
{
  "id": "call-2",
  "name": "job_search",
  "arguments": {"keyword": "Java 实习", "city": "北京"}
}
```

不支持原生工具调用的 Provider 使用统一 JSON Action Protocol（JSON 行动协议）：

```json
{"type":"tool_calls","calls":[{"id":"call-2","name":"job_search","arguments":{"city":"北京"}}]}
```

或：

```json
{"type":"final","content":"最终回答"}
```

### 3.5 Observation Payload（观察载荷）

工具执行得到业务字典后，Runtime 产生两份内容：

- `model_content`：最多 12,000 字符，作为下一轮 `role=tool` 消息；
- `safe_summary`：只含计数、来源、状态和截断原因，用于 Trace。

这两份不能混用。模型需要足够证据才能回答；审计表不应保存完整简历、职位描述或大段检索文本。

### 3.6 SSE Payload（服务器发送事件载荷）

```text
start -> delta -> delta -> ... -> end
```

`end.metadata.runtime_trace` 只包含公开步骤：

```json
{
  "runtime_trace": {
    "run_key": "chat-...",
    "status": "completed",
    "finish_reason": "stop",
    "steps": [
      {"sequence":1,"component":"chat_route_policy","kind":"routing","status":"completed"},
      {"sequence":2,"component":"chat_agent","kind":"model","status":"completed","duration_ms":320},
      {"sequence":3,"component":"chat_agent","kind":"tool_call","tool_name":"job_search","status":"completed"},
      {"sequence":4,"component":"chat_agent","kind":"tool_result","tool_name":"job_search","status":"completed"}
    ]
  }
}
```

当前 `delta` 是完整结果得到后的分块发送，不声称是上游 Token Streaming（词元级流式生成）。

## 4. Loop（循环）到底在哪里

循环只在 [AgentRuntime.execute](../../backend/app/agent_runtime/runtime.py) 中。简化后的等价逻辑：

```python
conversation = list(request.messages)
observations = []

for round_index in range(1, max_rounds + 1):
    turn = await provider.complete(conversation, tools=visible_tools)
    record_model_step(turn)

    if not turn.tool_calls:
        return RuntimeResult(content=turn.content, observations=observations)

    conversation.append(
        AgentMessage(role="assistant", tool_calls=turn.tool_calls)
    )

    for call in turn.tool_calls:           # 按模型顺序执行
        validate_name_access_and_arguments(call)
        raw = await asyncio.wait_for(executor(call), timeout=30)
        observation = build_observation(call.id, call.name, raw)
        observations.append(observation)
        conversation.append(
            AgentMessage(
                role="tool",
                name=call.name,
                tool_call_id=call.id,
                content=observation.model_content,
            )
        )
```

```mermaid
flowchart TD
  S[开始一轮] --> M[provider.complete]
  M --> V{动作有效?}
  V -->|格式错误且未修复| FIX[加入格式修复消息]
  FIX --> M
  V -->|再次错误| BAD[invalid_model_action]
  V -->|最终文本| SCHEMA{需要 Schema?}
  SCHEMA -->|合法| DONE[返回 RuntimeResult]
  SCHEMA -->|非法| INVALID[invalid_structured_response]
  V -->|ToolCall| LIMIT{次数超限?}
  LIMIT -->|是| STOP[limit_exceeded]
  LIMIT -->|否| CHECK[工具名 / 权限 / 参数校验]
  CHECK --> EXEC[顺序执行或生成安全错误观察]
  EXEC --> OBS[追加 role=tool 消息]
  OBS --> M
```

“工具结果如何传递”的答案就是：`handler dict -> JSON 字符串 -> ToolObservation -> AgentMessage(role="tool", tool_call_id=...) -> 下一次 provider.complete(messages)`。

## 5. 工具定义与双重权限校验

`ToolDefinition` 是运行事实来源：

```python
@dataclass(frozen=True)
class ToolDefinition:
    name: str
    skill_slug: str
    runtime_kind: str
    allowed_intents: tuple[str, ...]
    handler_name: str
    description: str
    input_schema: dict
    access_level: str = "read"
    summarizer: ToolSummarizer = summarize_tool_result
```

权限有两层：

1. `ChatRoutePolicy` 根据意图计算可见工具，控制模型“看见什么”；
2. Runtime 与 `ToolRegistry.run_many` 再校验 `access_level`、意图和 Handler（处理器），控制“实际能执行什么”。

Prompt（提示词）只能提示模型，不是安全边界。即使模型凭空返回一个工具名，Runtime 也会生成 `unknown_or_unavailable_tool` 观察；写工具会得到 `write_tool_forbidden`。

当前自主只读工具：

| 工具 | 读取内容 | 典型意图 |
| --- | --- | --- |
| `resume_profile` | 已解析简历摘要 | 岗位、简历、面试、辅导 |
| `resume_optimization_report` | 已存在优化报告 | 简历、面试、辅导 |
| `job_search` | 公开岗位 | 岗位、面试 |
| `application_list` | 本地投递记录 | 投递跟踪 |
| `knowledge_search` | PostgreSQL + Qdrant 知识证据 | 技术辅导、简历、面试 |
| `news_search` | 公开新闻 | 职业辅导 |

`assistant_memory` 是 Automatic Context（自动上下文），`selectable=False`，不会伪装成模型主动调用的工具。`SKILL.md` 是教学和 Prompt 契约，运行权限仍由 Python `ToolDefinition` 决定。

## 6. 参数、超时与上限

默认 `RuntimePolicy`：

```python
RuntimePolicy(
    max_model_rounds=4,
    max_tool_calls=6,
    tool_timeout_seconds=30.0,
    tool_result_char_limit=12_000,
)
```

Runtime 校验：必填字段、未知字段、常用 JSON 类型、枚举、字符串长度、数字范围和数组元素类型。校验失败、未知工具、超时或 Handler 异常不会伪装成成功，而是转成安全 Observation（观察），允许模型解释失败或改用已有信息。

多个 ToolCall（工具调用）按模型给出的顺序执行。原因是聊天工具共享同一业务数据库 Session（会话），并行执行会造成事务与连接线程安全问题。将来若并行，需要每个工具独立 Session、独立超时和确定性结果排序。

## 7. Provider（模型供应器）统一

业务可见接口只有：

```python
await provider.complete(
    messages,
    tools=None,
    response_schema=None,
    run_id=run_key,
)
```

### OpenAI Compatible（OpenAI 兼容）

`OpenAICompatibleProvider` 发送原生 `tools/tool_choice`，解析响应中的 `message.tool_calls`；结构化任务发送 `response_format.json_schema`。

### JSON Action Protocol（JSON 行动协议）

基础 Provider 把工具清单和严格行动格式加入 System Prompt（系统提示词），再把文本解析成 `ModelTurn`。格式错误由 Runtime 允许一次修复；第二次仍错误以 `invalid_model_action` 结束，不回到旧的“后端先执行工具”逻辑。

### Fallback Provider（降级供应器）

Fallback 在一个 `run_id` 首次成功后固定 Provider。工具循环中途切换模型会丢失风格、上下文解释和原生工具协议差异，因此同一 run 不允许无提示漂移。空响应也算失败，会继续尝试下一个 Provider。

## 8. Trace（运行轨迹）怎样落库

Workflow（工作流）创建一条 `agent_runs`，Runtime 与规则节点共享一个递增序号写 `agent_steps`：

```mermaid
erDiagram
  AGENT_RUNS ||--o{ AGENT_STEPS : contains
  AGENT_RUNS {
    uuid id
    string run_key
    string request_id
    string workflow
    string assistant_type
    string status
    string provider
    string model
    jsonb safe_metadata
  }
  AGENT_STEPS {
    uuid run_id
    int sequence
    string component
    string kind
    string status
    string tool_name
    int duration_ms
    jsonb input_summary
    jsonb output_summary
    string error_code
  }
```

Trace 失败会回滚自身并禁用记录，但不会让业务请求失败。记录内容刻意不包含：完整 Prompt、完整简历、完整职位描述、工具原始大结果、密钥或隐藏推理。

## 9. 如何新增一个只读工具

1. 在 `RUNTIME_TOOL_DEFINITIONS` 增加名称、描述、输入 Schema、意图范围和摘要器；
2. 在 `features/chat/tools.py` 实现 Handler；
3. 将工具放入明确的 `INTENT_TOOL_SCOPES`；
4. 更新对应 `SKILL.md`，但不要用 Markdown 授权；
5. 测试合法调用、未知参数、错误意图、超时、重复调用和摘要脱敏；
6. 确认前端只展示真实 `runtime_trace`。

如果工具会写数据库、发消息、创建任务或产生费用，不应加入 ChatAgent。为它提供显式 API 与确定性 Service（服务）。

## 10. 推荐调试和测试

```powershell
cd backend
pytest tests/agents/test_unified_agent_runtime.py -q
pytest tests/provider/test_native_tool_calling.py -q
pytest tests/provider/test_fallback_provider.py -q
pytest tests/skills/test_runtime_skill_registry.py -q
pytest tests/quality/test_unified_runtime_boundary.py -q
```

重点观察：模型回合数、`call_id`、工具消息的 `tool_call_id`、错误 Observation（观察）、`finish_reason` 与数据库 step 序号，而不是模型“看起来聪明不聪明”。
