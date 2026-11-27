"""Standalone checks for hermes-time-context (no Hermes runtime needed)."""
import importlib.util
import os
import sqlite3
import sys
import tempfile
import time
from pathlib import Path

PLUGIN = Path(__file__).resolve().parents[1] / "__init__.py"


def load(settings):
    spec = importlib.util.spec_from_file_location("htc", PLUGIN)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["htc"] = mod
    spec.loader.exec_module(mod)

    captured = {}

    class Ctx:
        def get_config(self, key, default=None):
            return settings.get(key, default)

        def register_middleware(self, kind, cb):
            captured["kind"] = kind
            captured["cb"] = cb

    mod.register(Ctx())
    assert captured["kind"] == "llm_request", captured
    return mod, captured["cb"]


def req(messages):
    return {"model": "x", "messages": messages}


ok = 0
fail = []


def check(name, cond, detail=""):
    global ok
    if cond:
        ok += 1
        print(f"  ✅ {name}")
    else:
        fail.append(name)
        print(f"  ❌ {name} {detail}")


base = {"timezone": "Asia/Shanghai", "refresh_interval_seconds": 60,
        "position": "prefix", "max_chars": 160, "enabled_platforms": [], "debug": False}

# 1. 默认 prefix：不新增消息，只改写返回请求里的最后一条 user
mod, cb = load(dict(base))
msgs = [{"role": "user", "content": "hello"}]
out = cb(req(msgs), session_id="s1", platform="feishu", api_call_count=1)
patched = (out or {}).get("request", {}).get("messages", [])
check("prefix 不新增消息", len(patched) == 1, repr(patched))
check("prefix 写入时间行", patched and patched[0]["content"].startswith(mod.TAG), repr(patched))

# 2. 宿主列表未被修改（深拷贝）
check("不污染宿主消息列表", msgs[0]["content"] == "hello", repr(msgs))

line = patched[0]["content"] if patched else ""
check("时间戳带时区", "+08:00[Asia/Shanghai]" in line, line)
check("含星期与间隔", "周" in line and "距上一条消息" in line, line)
check("单行", "\n" not in line.split("\n\n")[0], repr(line))

# 3. message 模式：追加一条 user
modm, cbm = load(dict(base, position="message"))
m3 = [{"role": "user", "content": "hi"}]
out3 = cbm(req(m3), session_id="s2", api_call_count=1)
pm3 = out3["request"]["messages"]
check("message 模式追加一条", len(pm3) == 2 and pm3[-1]["content"].startswith(mod.TAG), repr(pm3))
check("message 模式不污染宿主", len(m3) == 1, repr(m3))

# 4. 同轮 60s 内第二次请求不重复注入
out4 = cb(req(msgs), session_id="s1", platform="feishu", api_call_count=2)
check("同轮 60s 内跳过", out4 is None, repr(out4))

# 5. interval=0：每请求都注入
mod0, cb0 = load(dict(base, refresh_interval_seconds=0))
m5 = [{"role": "user", "content": "hi"}]
cb0(req(m5), session_id="s5", api_call_count=2)
out5 = cb0(req(m5), session_id="s5", api_call_count=3)
check("interval=0 每请求注入", out5 is not None, repr(out5))

# 6. 平台白名单
moda, cba = load(dict(base, refresh_interval_seconds=0, enabled_platforms=["feishu"]))
out6 = cba(req([{"role": "user", "content": "x"}]), session_id="s6", platform="cli", api_call_count=1)
check("平台白名单生效", out6 is None, repr(out6))

# 7. 空列表 / 异常输入 fail-open
check("空消息列表跳过", cb(req([]), session_id="s7") is None)
check("异常输入 fail-open", cb({"messages": None}, session_id="s8") is None)

# 8. 非法时区回退
modt, cbt = load(dict(base, timezone="Not/AZone", refresh_interval_seconds=0))
out8 = cbt(req([{"role": "user", "content": "x"}]), session_id="s9", api_call_count=1)
check("非法时区回退", out8 is not None, repr(out8))

# 9. 基线：跳过当前轮 user，取上一条
tmp = tempfile.mkdtemp()
db = Path(tmp) / "state.db"
con = sqlite3.connect(db)
con.execute("CREATE TABLE messages (session_id TEXT, role TEXT, content TEXT, "
            "tool_calls TEXT, timestamp REAL, active INTEGER)")
now = time.time()
con.executemany("INSERT INTO messages VALUES (?,?,?,?,?,1)",
                [("sx", "assistant", "prev answer", None, now - 3600),
                 ("sx", "user", "earlier question", None, now - 3000),
                 ("sx", "assistant", "", '[{"id":"c1"}]', now - 120),  # 工具调用，应跳过
                 ("sx", "tool", "result", None, now - 100),     # 工具结果，应跳过
                 ("sx", "user", "current question", None, now - 2)])
con.commit(); con.close()
os.environ["HERMES_HOME"] = tmp
modb, _ = load(dict(base))
delta = modb._last_message_ts("sx") - (now - 3000)
check("基线跳过工具与当前提示", abs(delta) < 1, f"delta={delta}")
os.environ.pop("HERMES_HOME", None)

# 10. 无基线时写 unavailable
line2 = modb._build_line(modb._now("Asia/Shanghai"), "Asia/Shanghai", None, 160)
check("无基线显示 unavailable", "unavailable" in line2, line2)

print(f"\n结果: {ok} 通过 / {len(fail)} 失败")
sys.exit(1 if fail else 0)
