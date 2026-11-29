"""异步任务层（arq + Redis）。

- ``tasks``：任务体，薄薄一层，调用 features 内的业务函数。
- ``worker``：arq WorkerSettings，声明任务、cron 计划、重试与超时。
- ``queue``：API 侧入队工具（入队失败降级为兜底扫描，不影响请求）。
"""
