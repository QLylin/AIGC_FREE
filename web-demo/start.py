"""部署入口：自己读取 PORT 环境变量启动 uvicorn，避免 shell 变量展开问题。"""
import os

import uvicorn

if __name__ == "__main__":
    port = int(os.environ.get("PORT", "3000"))
    # 访问日志由应用中间件输出脱敏版本（不记录分享 token / 查询串），关闭 uvicorn 原始 access log
    uvicorn.run("server:app", host="0.0.0.0", port=port, log_level="info", access_log=False)
