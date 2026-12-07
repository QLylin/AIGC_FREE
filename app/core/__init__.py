"""核心编排层。

不在此做 eager re-export：`infra.bus` 依赖 `core.events`，若这里导入 `core.pipeline`
会形成 `core → infra → core` 的循环导入。需要时直接导入子模块，例如
`from app.core.pipeline import VideoPipeline`。
"""
