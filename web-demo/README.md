# 智绘工坊 · 在线创作台（web-demo）

单端口 FastAPI 服务：多角色 Agent 策划 + 真实视频生成。

## 运行

```bash
pip install -r requirements.txt
python start.py            # 读取 PORT，默认 8000
```

## 结构

- `server.py`  HTTP 接口（方案 / 单角色重跑 / 生成 / 成片 / 作品库）
- `agents.py`  导演、编剧、分镜设计、抽卡、音频设计五个角色
- `llm.py`     OpenAI 兼容模型客户端（硅基流动 / DeepSeek / OpenAI / Gemini / 自定义）
- `pipeline.py` 文生图 → 配音 → 图生视频 → ffmpeg 合成
- `index.html` / `styles.css` / `app.js` 三栏工作台

## 密钥

- 策划层密钥与媒体层（硅基流动）密钥都由浏览器随请求提交，服务端只在单次调用中使用，不落盘、不写日志、不进响应。
