# WebUI WS 保活看门狗 · 半开连接根治（2026-12-11，用户实锤「前端不刷新」，commit 103f025）

> 一句话：index.html 加**应用层心跳 + 半开判死看门狗**——每 15s 发 `{"action":"ping"}`，
> 45s 收不到任何服务端帧即判半开、主动废弃旧连接重连；服务端（server.py）与 hub
> （instance_hub.py）各加 ping→pong 回声。根治「后端还在跑、前端不刷新、emit 的消息
> 收不到、状态点还恒绿」的静默失联。

## 症状与诊断指纹（用户两条观察）

| 用户看到 | 机制 |
|---|---|
| 没有显示断线（状态点恒绿） | `setOnline(false)` 只在 `onclose`/`onerror` 触发——半开时 close 帧走不到浏览器（TCP 路径已死），`ws.readyState` 恒 OPEN → 重连无从启动 |
| emit/广播的消息收不到 | 服务端 `_broadcast`/hub `_notify_pages` 照常发——事件全写进僵尸连接，进 TCP 缓冲黑洞，不报错、不到达 |

即「半开连接死区」：网络路径断但双方都以为连接活着。旧链路在此场景**永不
自愈**——onclose 不触发 → 重连不启动 → 只能用户手动刷新。

## 前端机制（src/static/index.html，两形态共用）

- **心跳**：连接建立后每 **15s** 发 `{"action":"ping"}`；
- **摸头**：`onmessage` 收到**任何**服务端帧都摸 `_wsLastMsg`（含 pong / 直连形态服务端 30s `_ping`）；
- **判死**：**45s 无任何服务端帧 → 判半开** → 主动废弃旧连接、立即重连（不依赖 onclose 触发）；
- **后台页防假阳性**：`document.hidden` 时暂停判定与心跳（浏览器节流会假阳性），回前台立即补发一次心跳校验；
- **autoReconnect 默认翻转**：原键全页无写入点恒 `false`（即使 onclose 触发也从不重连）——改 **opt-out**（除非显式存 `'false'`，默认开）；
- `onclose` 里清看门狗定时器；`onopen` 重置摸头时间并重启看门狗。

## 服务端回声（验活=发送+接收双通路）

- **直连形态**（src/server.py）：收到 `{"action":"ping"}` 回 `{"type":"pong"}`；另有既有 30s 应用层 `_ping` 兜底摸头；
- **hub 形态**（src/instance_hub.py）：页面 WS 的 ping 由 **hub 直答**——不占桥带宽、离线态也不惊动实例；
- 冒烟：`test_hub_page_ping_pong`（离线态页面 ws 发 ping → 5s 内收 pong）。

## 修复后时序

网络抖动 → 半开 → 最坏 **45+5s** 内前端主动判死重连 → `onopen` 自动 `_verifyBusy` 对账 +
hub 页/直连页 `current_history` 补历史 → 状态点短暂红一下即恢复绿，不再静默死。

## 生效方式

| 页面 | 动作 |
|---|---|
| hub 页（`localhost:9100/<repo>/`） | 刷新浏览器即全生效（hub 已带 pong 直答 + 页面已带看门狗） |
| 直连实例页（`:8000/`、`/agents/<id>`） | 刷新即得看门狗（服务端 30s `_ping` 保证判定不假阳性）；pong 分支等实例下次重启补上 |

## 注意事项

- **桥循环不是本案根因**：hub↔实例桥（chat.py 侧）本有 `except` + 5s 重连，健壮——盲区只在浏览器↔hub/服务端这一段；
- pong 是空闲期的唯一摸头帧——服务端若吞掉 ping 回声，看门狗会把健康连接误判半开（表现为周期性自刷）；
- 后台节流假阳性已防，但若浏览器整体冻结标签页超时更狠，回前台补发心跳仍能正确判定。

## 相关页面

- [实例 Hub](../architecture/instance-hub.md)（hub 侧 ping 直答、后记六/七/八）
- [多实例组网](../architecture/multi-instance.md)（hub 形态与直连形态的组网全景）