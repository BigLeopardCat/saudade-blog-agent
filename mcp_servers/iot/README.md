# Saudade IoT MCP Server (`saudade-mcp-iot`)

独立的标准 **Model Context Protocol（JSON-RPC 2.0 over stdio）** 服务器，用于把 ESP32 OLED 设备展示能力与 Saudade Blog Agent 核心运行时彻底解耦。

## 提供工具

- `iot_list_devices`：查询当前用户已授权的 ESP32 OLED 设备列表与在线状态。
- `iot_oled_display`：向指定设备屏幕发送展示文字。

## 环境变量

- `DEVICE_SERVICE_URL`：设备网关地址（默认 `http://127.0.0.1:3000/api/device-gateway`）
- `IOT_DELEGATION_TOKEN`：可选设备访问委托令牌

## 接入方式

任何支持 stdio MCP 的宿主（Saudade Agent v2、Claude Desktop、Cursor 等）均可直接启动：

```bash
python3 mcp_servers/iot/server.py
```
