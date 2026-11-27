# hermes-time-context

给 Hermes 补一只时钟：**每次模型请求都带上当前时间与“距上次对话多久”**，不再依赖系统提示里那行会过期的日期。

> 背景：Hermes 会在系统提示里写 `Today's date (as of the last context rebuild)`，但这行**只在上下文重建（压缩 / 换模型）时刷新**。长会话可以跨好几天，模型却以为还在重建那天。
> 本插件参考 DeepSeekHarness 的 [`@deepseek-ai/dsh-time-context`](https://www.npmjs.com/package/@deepseek-ai/dsh-time-context) 的思路，用 Hermes 的 `llm_request` middleware 实现。

## 注入的样子

```
[time-context] 2026-11-27T16:30:12+08:00[Asia/Shanghai] 周五 · 距上一条消息 3h 12m 5s
```

- 位置：请求消息的**末尾**（prefix 模式下并入最后一条 user 消息的副本）→ 不动前缀，KV cache 不受影响
- 基线：`state.db` 里**当前轮之前**那条消息的时间戳 → 数字的含义是“距上次对话多久”，而不是 0 秒
- 没有基线时如实写 `unavailable`，不猜

## 安装

```bash
# 方式一：直接放到 Hermes 插件目录
git clone https://github.com/zhileyo/hermes-time-context ~/.hermes/plugins/hermes-time-context

# 方式二：已有目录（离线拷贝）
cp -r hermes-time-context ~/.hermes/plugins/

# 启用
hermes plugins enable hermes-time-context
hermes plugins list | grep time-context      # 应显示 enabled
```

无需重启网关；`enable` 会热重载插件。若当前会话已在运行，**下一条请求**即生效。

## 配置

写入 `~/.hermes/config.yaml`：

```yaml
plugins:
  entries:
    hermes-time-context:
      settings:
        timezone: Asia/Shanghai        # IANA 时区；留空 = 宿主时区
        refresh_interval_seconds: 60   # 同一轮内两次注入的最小间隔；0 = 每个请求都注入
        position: prefix               # prefix（默认，不新增消息）| message（追加一条 user 消息）
        max_chars: 160                 # 单行长度上限
        enabled_platforms: []          # 例：[feishu, cli]；空 = 全部平台
        debug: false                   # true 时每次注入/跳过都写日志
```

也可以用 CLI：

```bash
hermes config set plugins.entries.hermes-time-context.settings.timezone Asia/Shanghai
hermes config set plugins.entries.hermes-time-context.settings.refresh_interval_seconds 60
```

### 两处行为说明

| 场景 | 行为 |
|---|---|
| 每轮的第一个请求 | **总是注入**（忽略 interval），保证“今天几号”永远新鲜 |
| 同一轮的工具循环 | 距上次注入不足 `refresh_interval_seconds` 则跳过，控制 token |
| 平台不在 `enabled_platforms` | 完全不注入 |
| `state.db` 读不到 / 被锁 | 降级为 `unavailable`，**绝不影响请求** |

## 为什么用 prefix 而不是新增消息

Hermes 的消息没有来源标记（DeepSeekHarness 有 `source: {kind: plugin}`）。如果直接追加一条 user 消息，它会和真实用户消息长得一样，可能出现在会话历史/界面里。

prefix 模式的做法：

1. 先 `deepcopy` 请求里的 messages
2. 把时间行拼到最后一条 user 消息的副本前面
3. 只把副本写回请求

所以**宿主的会话历史一个字节都不会变**，模型只在这一次请求里看到时间。

想换成追加消息：`position: message`（同样只改副本，不污染历史）。

## 验证

```bash
hermes config set plugins.entries.hermes-time-context.settings.debug true
tail -f ~/.hermes/logs/gateway.log | grep time-context
```

应看到：

```
hermes-time-context registered (tz='Asia/Shanghai', interval=60s, position=prefix)
time-context: injected '[time-context] 2026-11-27T16:30:12+08:00[Asia/Shanghai] 周五 · 距上一条消息 3h 12m 5s'
```

自测（不依赖 Hermes 运行时）：

```bash
python3 tests/test_middleware.py     # 16 项断言
```

## 卸载

```bash
hermes plugins disable hermes-time-context
rm -rf ~/.hermes/plugins/hermes-time-context
```

## 兼容性

- 只用标准库（`sqlite3` / `zoneinfo` / `datetime`），无第三方依赖
- 依赖 Hermes 的 `llm_request` middleware 扩展点（公开插件 API）
- 读取 `state.db` 为**只读**，失败即降级

## License

MIT
