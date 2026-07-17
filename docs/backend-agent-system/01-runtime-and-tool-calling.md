# 01. 统一运行时与工具调用实现

本文从代码层解释模型如何真正调用工具。建议一边阅读，一边打开 [AgentRunner](../../backend/app/agents/runtime/runner.py)、[Provider 数据类型](../../backend/app/core/providers/models.py) 和 [工具注册表](../../backend/app/agents/skills_registry.py)。

## 1. 要解决的核心问题

旧聊天链路大致是：

```text
Planner（规划器）
  -> 参数提取器
  -> 后端一次性执行计划工具
  -> 把 tool_context 交给回答模型
```

它的问题不是“不能使用工具”，而是回答模型没有行动权：工具在模型回答前已经执行完，模型不能看到第一个工具结果后再决定是否需要第二个工具。

真正的 Agent 循环应当是：

```text
模型决策 -> 工具调用 -> 观察结果 -> 模型继续决策 -> 最终答案
```

因此本项目把模型调用权、工具回灌和终止条件集中到 `AgentRunner.execute`。

## 2. Runtime 在系统中的位置

```mermaid
flowchart LR
  S["Service（业务服务）"] --> C["AgentContext（运行上下文）"]
  S --> MSG["AgentMessage 列表"]
  S --> SPEC["ToolSpec 工具规格"]
  C --> R["AgentRunner.execute"]
  MSG --> R
  SPEC --> R
  R <--> P["LLMProvider（模型供应器）"]
  R --> V["权限与参数校验"]
  V --> E["Tool Executor（工具执行器）"]
  E --> O["Observation（观察结果）"]
  O --> R
  R --> OUT["AgentRunResult（运行结果）"]
  R --> TRACE[("agent_runs / agent_steps")]
```

Service 负责准备业务上下文，Runtime 负责控制模型回合，Provider 负责屏蔽模型厂商差异，Tool Executor 负责调用实际业务服务。四者不能混在一起，否则会出现模型协议、数据库事务和业务规则相互耦合。

## 3. 统一内部数据类型

源码位于 [backend/app/core/providers/models.py](../../backend/app/core/providers/models.py)。

### 3.1 AgentMessage：统一消息

```python
@dataclass(frozen=True)
class AgentMessage:
    role: Literal["system", "user", "assistant", "tool"]
    content: str = ""
    name: str | None = None
    tool_call_id: str | None = None
    tool_calls: tuple["ToolCall", ...] = ()
```

为什么不直接传厂商字典：OpenAI、Ollama 和其他兼容服务的字段细节可能不同。业务层只依赖统一消息，Provider 再转换为厂商请求。

四种角色的职责：

- `system`：系统约束、工具行为和输出规范；
- `user`：用户问题或格式修复提示；
- `assistant`：模型文本，以及模型提出的工具调用；
- `tool`：某次工具调用对应的观察结果，通过 `tool_call_id` 关联。

### 3.2 ToolSpec：给模型看的工具说明

```python
@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    parameters: dict[str, Any]
    access: Literal["read", "write"] = "read"
```

`parameters` 使用 JSON Schema（JSON 结构约束）。例如知识库工具：

```python
ToolDefinition(
    name="knowledge_search",
    description="检索项目知识库并返回带来源的技术证据。",
    parameters={
        "type": "object",
        "properties": {
            "query": {"type": "string"},
            "limit": {"type": "integer", "minimum": 1, "maximum": 10},
            "min_score": {"type": "number", "minimum": 0, "maximum": 1},
        },
        "required": ["query"],
        "additionalProperties": False,
    },
)
```

描述告诉模型何时使用，Schema 告诉模型如何传参，`access` 则提供后端不可绕过的权限标记。

### 3.3 ToolCall：模型提出的动作

```python
@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any]
```

`id` 很重要，因为一次模型回合可以提出多个调用。工具观察必须精确关联到原调用，不能只靠工具名猜测。

### 3.4 ModelTurn：标准化模型回合

```python
@dataclass(frozen=True)
class ModelTurn:
    content: str = ""
    tool_calls: tuple[ToolCall, ...] = ()
    finish_reason: str = "stop"
    provider: str | None = None
    model: str | None = None
```

Provider 无论返回原生 `tool_calls`，还是 JSON 动作文本，最终都要归一化成 `ModelTurn`。Runtime 因此不关心模型厂商。

## 4. AgentContext 与 AgentPolicy

源码位于 [backend/app/agents/runtime/base.py](../../backend/app/agents/runtime/base.py)。

```python
@dataclass(frozen=True)
class AgentContext:
    provider: LLMProvider
    request_id: str
    assistant_type: str
    metadata: dict[str, Any] = field(default_factory=dict)

@dataclass(frozen=True)
class AgentPolicy:
    mode: Literal["autonomous", "state_machine", "structured"]
    max_model_rounds: int = 4
    max_tool_calls: int = 6
    tool_timeout_seconds: float = 30.0
    tool_result_char_limit: int = 12_000
```

`AgentContext` 保存一次请求的 Provider、请求标识和审计上下文。`AgentPolicy` 保存不能交给 Prompt 保证的硬限制。

为什么限制必须写在代码中：Prompt 只能影响模型意愿，不能阻止异常模型无限调用、构造超大结果或长时间占用连接。真正的资源边界必须由 Runtime 计数和超时。

## 5. Agent 定义为什么很薄

结构化 Agent 通常只声明配置。例如简历评分 Agent：

```python
class ResumeScoringAgent:
    agent_name = "resume_scorer"
    assistant_type = "resume_assistant"
    runtime_owned = True
    runtime_mode = "structured"
    system_template_id = "resume/score"
    temperature = 0.1
    max_tokens = 1600
```

这里没有直接调用 Provider。`runtime_owned = True` 表示调用权交给 `AgentRunner.run`。这样做有三个好处：

1. 所有模型节点使用相同的错误和追踪协议；
2. 业务 Agent 不再各自复制 Provider 调用代码；
3. 可以用架构测试禁止 Service 绕过 Runtime 调用 `provider.generate`。

聊天自主模式不会只调用 `run`，而是由 `ChatService` 直接调用 `execute`，因为它还要传入动态工具集合和工具执行器。

## 6. execute 主循环逐步拆解

下面是 [runner.py](../../backend/app/agents/runtime/runner.py) 的核心逻辑简化版：

```python
visible_tools = [tool for tool in tools if tool.access == "read"]
conversation = list(messages)

for round_index in range(1, policy.max_model_rounds + 1):
    turn = await provider.complete(
        conversation,
        tools=visible_tools,
        response_schema=response_schema,
    )

    if not turn.tool_calls:
        return final_result(turn.content)

    conversation.append(
        AgentMessage(role="assistant", tool_calls=turn.tool_calls)
    )

    for call in turn.tool_calls:
        error = validate(call)
        observation = error_observation(error) if error else await execute(call)
        conversation.append(
            AgentMessage(
                role="tool",
                name=call.name,
                tool_call_id=call.id,
                content=json.dumps(observation),
            )
        )
```

### 6.1 第一步：只暴露 read（只读）工具

```python
visible_tools = [tool for tool in (tools or []) if tool.access == "read"]
```

写工具甚至不会进入模型可见清单。模型若凭空编造写工具名，只会得到 `unknown_or_unavailable_tool`，后端不会执行。

### 6.2 第二步：调用 Provider.complete

Runtime 传入完整对话和工具清单。返回结果统一为 `ModelTurn`，因此后续分支只判断“有无工具调用”。

### 6.3 第三步：没有工具调用就是 final（最终答案）

如果 `turn.tool_calls` 为空且文本非空，运行正常结束。如果文本为空，则以 `empty_response` 结束，业务层可以生成受控 fallback（降级答案）。

### 6.4 第四步：校验并顺序执行工具

Runtime 校验：

- 工具是否存在且在本次可见范围；
- 工具是否只读；
- 必填参数是否存在；
- 是否出现 Schema 外参数；
- 参数基础类型是否匹配；
- 工具调用总数是否超过上限。

当前实现按模型给出的顺序执行多个工具，原因是多个 Handler（处理器）可能共享同一个 SQLAlchemy Session（数据库会话）。盲目并发可能导致事务状态冲突。

### 6.5 第五步：工具超时和异常也是 observation

```python
try:
    observation = await asyncio.wait_for(
        tool_executor(call),
        timeout=policy.tool_timeout_seconds,
    )
except TimeoutError:
    observation = {"ok": False, "error": "tool_timeout"}
except Exception as exc:
    observation = {
        "ok": False,
        "error": "tool_execution_error",
        "error_type": type(exc).__name__,
    }
```

为什么不立即把异常抛给用户：工具失败本身也是模型下一步需要知道的事实。模型可以根据安全错误选择解释限制、改用另一个只读工具或给出不依赖该工具的答案。

### 6.6 第六步：裁剪工具结果

```python
serialized = json.dumps(observation, ensure_ascii=False)
content = serialized[: policy.tool_result_char_limit]
```

工具原始结果可能很大。限制注入字符数可以控制上下文成本，并降低检索内容挤掉 system prompt（系统提示词）的风险。

## 7. 两类 Provider 工具协议

### 7.1 OpenAI 兼容原生协议

[OpenAICompatibleProvider](../../backend/app/core/providers/openai_compatible_provider.py) 发送：

```json
{
  "model": "qwen-plus",
  "messages": [
    {"role": "system", "content": "..."},
    {"role": "user", "content": "讲一下 JVM 内存模型"}
  ],
  "tools": [
    {
      "type": "function",
      "function": {
        "name": "knowledge_search",
        "description": "检索项目知识库并返回带来源的技术证据。",
        "parameters": {"type": "object", "properties": {}}
      }
    }
  ],
  "tool_choice": "auto"
}
```

Provider 从响应的 `message.tool_calls` 读取工具名和 JSON 参数，再生成统一 `ToolCall`。

### 7.2 JSON action（JSON 动作）降级协议

不支持原生工具调用的 Provider 使用 [LLMProvider.complete](../../backend/app/core/providers/base.py) 构造严格协议：

```json
{"type":"tool_calls","calls":[{"id":"call-1","name":"knowledge_search","arguments":{"query":"JVM 内存模型"}}]}
```

结束时返回：

```json
{"type":"final","content":"根据检索片段，JVM 内存区域可以分为……"}
```

如果 JSON 无法解析，Provider 返回 `finish_reason="invalid_action"`。Runtime 最多追加一次格式修复提示；第二次仍失败则以 `invalid_model_action` 结束，不再回退旧的“服务端预执行工具”链路。

## 8. Fallback Provider 为什么要固定模型

工具循环不是相互独立的单轮请求。第二轮模型必须理解第一轮自己生成的 `tool_call_id` 和工具观察。如果第一轮使用模型 A，第二轮突然切换到模型 B，可能出现协议风格、上下文理解和工具调用 id 不一致。

因此 [FallbackProvider](../../backend/app/core/providers/fallback_provider.py) 使用 `run_id` 记录本次运行首次成功的 Provider：

```mermaid
flowchart LR
  R1["Run 第 1 轮"] --> A{"Provider A 成功？"}
  A -->|是| PIN["固定 Provider A"]
  A -->|否| B["尝试 Provider B"]
  B --> PIN2["固定 Provider B"]
  PIN --> R2["后续所有回合继续 A"]
  PIN2 --> R3["后续所有回合继续 B"]
```

固定之后若该 Provider 在中途失败，运行会明确失败，而不是偷偷切换模型破坏工具上下文。

## 9. 工具从定义到执行

工具有四层：

```mermaid
flowchart LR
  D["ToolDefinition 工具定义"] --> S["ToolSpec 模型规格"]
  S --> C["ToolCall 模型调用"]
  C --> R["Runtime 校验"]
  R --> X["ChatToolExecutor"]
  X --> B["业务 Service / Repository"]
  B --> O["Observation"]
```

以 `knowledge_search` 为例：

1. [skills_registry.py](../../backend/app/agents/skills_registry.py) 定义名称、描述、Schema、意图范围和 Skill 契约。
2. `tool_specs_for_names` 把定义转换为模型可见的 `ToolSpec`。
3. 模型生成 `ToolCall`。
4. Runtime 校验调用。
5. [chat_tool_service.py](../../backend/app/services/chat_tool_service.py) 把调用转给 `KnowledgeRagService`。
6. 检索结果作为 observation 回灌。

当前可自主选择的工具：

| 工具 | 作用 | 是否产生副作用 |
| --- | --- | --- |
| `resume_profile` | 读取默认简历画像和评分摘要 | 否 |
| `resume_optimization_report` | 读取已有优化报告 | 否 |
| `job_search` | 检索公开岗位并生成匹配解释 | 否 |
| `application_list` | 读取本地投递记录 | 否 |
| `knowledge_search` | 检索技术知识库 | 否 |
| `news_search` | 检索公开新闻 | 否 |

`assistant_memory` 标记为 `automatic_context=True`，由 Service 自动注入，不允许模型主动调用。这样避免把长期记忆伪装成一个可以任意读取的工具。

## 10. 运行审计如何实现

Runtime 从 `AgentContext.metadata["run_recorder"]` 取得记录器。开始时创建 `agent_runs`，每次模型、工具调用、工具结果和校验生成一条 `agent_steps`，结束时更新状态。

```mermaid
sequenceDiagram
  participant R as AgentRunner
  participant REC as SqlAgentRunRecorder
  participant DB as PostgreSQL

  R->>REC: start(run_key, workflow, user_id)
  REC->>DB: INSERT agent_runs
  R->>REC: record_step(model)
  REC->>DB: INSERT agent_steps sequence=1
  R->>REC: record_step(tool_call)
  REC->>DB: INSERT agent_steps sequence=2
  R->>REC: record_step(tool_result)
  REC->>DB: INSERT agent_steps sequence=3
  R->>REC: finish(status, provider, model)
  REC->>DB: UPDATE agent_runs
```

安全摘要会过滤 `prompt`、`messages`、`resume_text`、`raw_jd` 和 `content` 等字段。工具参数只记录键名，列表只记录数量，嵌套对象只记录有限键名。

记录器自身失败时会回滚并禁用本次记录，不让审计故障破坏主业务。这是 observability（可观测性）不能反向影响 availability（可用性）的设计。

## 11. 一次知识库工具调用示例

假设模型第一轮返回：

```json
{
  "type": "tool_calls",
  "calls": [
    {
      "id": "call-knowledge-1",
      "name": "knowledge_search",
      "arguments": {"query": "JVM 内存模型", "limit": 5}
    }
  ]
}
```

工具执行后，Runtime 追加：

```json
{
  "role": "tool",
  "name": "knowledge_search",
  "tool_call_id": "call-knowledge-1",
  "content": "{\"total\":3,\"hits\":[...],\"retrieval_sufficient\":true}"
}
```

模型第二轮不需要重新猜测检索结果，而是直接基于这条观察生成 final（最终答案）。这正是“模型自主工具调用”和“后端预先拼接 tool_context”的关键区别。

## 12. 当前实现限制

- JSON Schema 校验目前覆盖必填字段、未知字段和基础类型；`minimum`、`maximum` 等完整 Schema 约束主要由工具内部归一化继续保证，可考虑引入标准校验器统一处理。
- `response_schema` 已进入接口，但部分结构化节点仍通过 Prompt 约束、`extract_json_object` 和业务归一化实现，尚未全部使用 Provider 原生结构化输出。
- 工具结果按工具名存入 `tool_results`；同一工具在一次运行中多次调用时，最终映射只保留最后一次结果，而 step 审计仍保留每一次调用。
- 当前 `stream` 对 Runtime-owned Agent（由运行时托管的 Agent）是在完整结果生成后分块输出，并非原生逐 Token（词元）转发。
- 多工具顺序执行保证数据库会话安全，但延迟会随工具数量线性增长。

## 13. 推荐调试顺序

遇到工具没有调用时，按下面顺序检查：

1. Planner 识别出的 `intent（意图）` 是否正确；
2. `turn.tools` 是否包含目标工具；
3. `tool_specs_for_names` 是否生成规格；
4. Provider 是否返回 `tool_calls` 或合法 JSON 动作；
5. Runtime step 是否出现 `unknown_or_unavailable_tool` 或 `invalid_tool_arguments`；
6. Handler 是否注册到 `ChatToolExecutor.registry`；
7. 工具 observation 是否被截断或返回错误；
8. 模型第二轮是否根据 observation 生成 final。

对应测试入口：

- [test_unified_agent_runtime.py](../../backend/tests/agents/test_unified_agent_runtime.py)
- [test_chat_autonomous_tools.py](../../backend/tests/chat/test_chat_autonomous_tools.py)
- [test_native_tool_calling.py](../../backend/tests/provider/test_native_tool_calling.py)
- [test_unified_runtime_boundary.py](../../backend/tests/quality/test_unified_runtime_boundary.py)
