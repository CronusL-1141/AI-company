---
name: os-up
description: 确认 AI Team OS 服务在跑，异常时按正确方式重启
---

# /os-up — 启动/确认服务

MCP 建立连接时会复用同一份数据库的兼容服务，必要时按需启动。API 打开数据库前先取得服务锁，
同库的第二个新版 API 进程会在打开数据库前退出。日常启停使用共享运行时的入口。

1. 调 `os_health_check` 检查 MCP 能否访问 API。运行 `aiteam service status` 查看实际地址、版本、启动来源与管理方式。找不到 `aiteam` 命令时，用 `python3 -m aiteam` 代替，下同。
2. 按需服务已停止或已暂停时，运行 `aiteam service start`。托管服务由原管理器恢复。
3. 本机 API 持续无应答或 MCP 连不通时，在终端运行 `aiteam service restart`。MCP 可用时，也可调用 `os_restart_api` 在原地址重启。
4. 接口不兼容时，按原提示更新指定安装。发现旧启动入口时，更新对应安装，或移除已不用的那份。

## Dashboard

由 API 在**同一个端口**以 SPA 方式提供，打开 API 地址就是看板，不需要单独启动、也没有
独立端口。只有要改前端源码时才 `cd dashboard && npm run dev`（vite 端口 5174）。
