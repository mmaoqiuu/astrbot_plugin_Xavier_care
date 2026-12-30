# CHANGELOG

## 0.1.0
* 新增：接入 perceptkit（>=0.10.0），睡眠偏晚 / 睡眠不足 / 血氧偏低三条规则。
* 新增：WakePort 注入失败退兜底直发，直发成功仍返回 accepted（防重投双发）。
* 新增：bedtime HH:MM 转距 00:00 分钟数，阈值规则按分钟比较。
