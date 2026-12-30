# astrbot_plugin_xavier_proactive 设计文档 v0.1.1「只记录不发送（试运行）」

## 1. 背景与目标
v0.1.0 直接向固定会话发消息，与 astrbot_plugin_Xavier_care(v2.7.0) 的健康关怀存在重复打扰风险。
本次目标：新增「试运行模式」，信号照常评估、事件照常落库，但**不发任何消息**，只把本该发的内容写进本地日志，便于观察数据是否可信。

## 2. 范围
只改本插件，不动 Xavier_care。

## 3. 配置项（_conf_schema.json 新增）
- `dry_run`（bool，默认 **true**）
  名称：试运行（只记录不发送）
  说明：开启后所有对外发送被拦截，只写日志；确认数据正常后再关闭。

## 4. 行为变更
### 4.1 发送入口统一拦截
现有两个出口：`_send_now`（主 loop 同步注入）与 `_fallback_send`（兜底异步发送）。
两者入口第一行判断 `self.config.get("dry_run", True)`：
- 为真：调用 `_record_dry_run(event)`，**返回 True**（视为已投递，避免同一事件反复重试刷库）。
- 为假：走原逻辑，行为与 v0.1.0 完全一致。

### 4.2 试运行日志
路径：`data/plugin_data/astrbot_plugin_xavier_proactive/dry_run.jsonl`
每行一条 JSON：`ts / event_type / level / message / subject / source`
按天不清空，便于回溯；单文件超过 5MB 时自动改名为 `dry_run.<日期>.jsonl` 后重开。

### 4.3 指令
`/proactive_status` 输出增加两行：
- `模式：试运行（不发送）` 或 `模式：正常发送`
- `今日拦截：N 条`（从 dry_run.jsonl 当天行数统计）

### 4.4 启动日志
启动时打印一行：`[xavier_proactive] 已启动（试运行：不发送）`，让人一眼看出当前是拦截状态。

## 5. 数据与安全
- 不新增网络请求，不写入插件目录外文件。
- dry_run.jsonl 只含信号摘要与文案，不含原始健康明细。

## 6. 版本
metadata.yaml：0.1.0 → 0.1.1
CHANGELOG.md：新增 v0.1.1 条目（试运行模式、/proactive_status 增强）。

## 7. 验收
1. 重载后日志出现「已启动（试运行：不发送）」。
2. 触发一条信号后，会话**收不到**任何消息，`dry_run.jsonl` 多一行。
3. `/proactive_status` 显示「模式：试运行（不发送）」且拦截数 +1。
4. 把 `dry_run` 关掉重载，消息能正常发出。

## 8. 不在本次范围
- 冷却窗口、care 与新插件的分工策略（等试运行数据出来再定）。
