# 前端（React + TypeScript + Vite + Tailwind）

技术栈：React 18 + TypeScript 5 + Vite 5 + Tailwind CSS 3（PostCSS 方式）。

## 本机运行

```powershell
cd frontend/app
npm install
npm run dev
```

浏览器打开 `http://localhost:5173`。

## 类型检查 / 测试 / 构建

```powershell
npm run typecheck   # tsc --noEmit
npm test            # Node 内置测试运行 SSE 帧解析器单测（src/lib/sse.test.ts）
npm run build       # tsc --noEmit && vite build
```

## npm 慢/失败时换国内镜像

```powershell
npm config set registry https://registry.npmmirror.com
```

然后再 `npm install`。

## 目录结构

```
src/
  main.tsx                  # 入口（ErrorBoundary 包裹 App）
  App.tsx                   # 主布局：Header + 左侧卡片（家电/历史/长期记忆/安全手册）+ Chat
  api.ts                    # 类型化 API 封装 + 游客 token 持久化 + SSE 流式诊断
  types.ts                  # 前端类型（Appliance/History/Memory/Diagnosis/SSE 事件等）
  lib/
    sse.ts                  # 纯函数 SSE 帧增量解析器（跨 chunk / CRLF / 多行 data / 心跳）
    sse.test.ts             # SSE 解析器单测（node:test）
  index.css                 # Tailwind 指令 + 全局样式
  data/mock.ts              # 早期模拟数据，当前未使用
  components/
    Header.tsx              # 顶栏
    ApplianceList.tsx       # 我的家电（展开详情 / 加入 / 删除二次确认）
    HistoryList.tsx         # 维修历史（展开详情 / 删除二次确认）
    MemoryPanel.tsx         # 长期记忆（查看 / 单条删除 / 清空）
    SafetyManual.tsx        # 通用安全手册（静态）
    Chat.tsx                # 提问交互区（SSE 流式展示 + 阶段状态 + 取消 + 图片上传）
    ErrorBoundary.tsx       # 渲染错误边界（异常兜底 + 刷新按钮）
```

## 后端对接

- `vite.config.js` 已配置 `/api` 代理到 `http://127.0.0.1:8000`（FastAPI）。
- 登录态对用户透明：`api.ts` 首次请求向 `POST /api/auth/guest` 领取 JWT 并存入 `localStorage`，所有请求自动带 `Authorization: Bearer ...`；401 时重新领取并重试一次。
- `Chat.tsx` 调用 `diagnoseStream()` 请求 `POST /api/diagnose/stream`（SSE）：
  - 根据 `node_start` / `tool` / `retrieval` / `safety` 事件展示阶段状态；
  - 根据 `token` 事件增量展示文本，`done` 中的最终结果作为权威诊断（包含安全等级、`hypotheses`、`safety_check`、`citations` 引用来源、`evidence_status`）；
  - 首轮 `done{status:'need_info'}` 保存 `thread_id` 并展示追问，下一轮以 `{thread_id, answer}` 继续流式诊断；
  - 流式期间显示“取消”按钮，通过 `AbortController` 中止请求并提示已取消，不产生未捕获异常；组件卸载/切换家电时同样中止流并清理 `thread_id`；
  - 流内 `error` 事件/非 2xx 统一错误体/网络错误转为可读提示。
- `App.tsx` 启动时并行拉取家电名单与维修历史；加载失败展示可重试错误条，新增/删除/保存历史失败也有可见提示。
- 长期记忆：侧栏 `MemoryPanel.tsx` 展示当前 token 用户的记忆，可单条删除或清空。

## 已知限制

- 后端当前 `token` 事件是对节点生成文本的确定性分块（默认 12 字符），并非真实 provider 逐 token 流；`done` 为最终权威结果。
- 前端测试覆盖类型检查、构建与 SSE 解析器单测；未做真实浏览器 E2E 与真实 LLM/外部服务联调。
- 游客 JWT 无用户名/密码登录体系；演示环境使用本地 `localStorage` 保存 token。
