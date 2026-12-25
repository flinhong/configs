# Clash 订阅聚合工具

自动从多个公开源采集、过滤、去重并合并 Clash 代理配置文件。

## 功能

- 从多个公开源自动获取免费代理节点
- 过滤本地 IP、无效节点和含 `reality-opts` 但缺失 `short-id` 的节点
- 按 `server:port` 与节点名去重，并清理组内悬空引用
- 规则集（RULE-SET）使用 [Loyalsoldier/clash-rules](https://github.com/Loyalsoldier/clash-rules)，下载到 `public/rules/` 后改由自有 CDN 提供；provider 清单和规则映射可在 `sources.yaml` 中调整
- 合并到主配置文件，生成负载均衡和自动选择节点组
- 通过 GitHub Actions 定时自动运行（每 8 小时）

## 项目结构

```
├── src/
│   └── get_clash_subscribe/
│       ├── main.py          # 主程序
│       └── test_main.py     # 自检脚本（无外部依赖）
├── .github/
│   └── workflows/
│       ├── main.yml         # 自动采集工作流（每 8 小时）
│       └── clear.yml        # 每周清理提交记录
├── public/
│   └── subscribe/           # 输出目录（clash.yml）
├── pyproject.toml           # Python 依赖配置
└── uv.lock                  # uv 锁文件
```

## 依赖

- Python >= 3.13
- pyyaml >= 6.0.2
- requests >= 2.32.3

## 本地运行

```bash
uv run python ./src/get_clash_subscribe/test_main.py   # 自检
uv run python ./src/get_clash_subscribe/main.py
```

生成的配置文件输出至 `public/subscribe/clash.yml`。

## GitHub Actions

### 自动采集

`.github/workflows/main.yml` 负责：

1. 手动触发（`workflow_dispatch`）或每 8 小时定时触发
2. 使用 `uv` 安装 Python 和依赖
3. 执行 `main.py` 生成订阅
4. 自动提交并推送更改到仓库

### 清理提交记录

`.github/workflows/clear.yml` 每周一凌晨 2 点触发，重建仓库历史以保持提交记录简洁。

## 输出配置说明

合并后的配置包含以下代理组：

- **🪐 负载均衡** — 使用一致哈希策略的负载均衡组
- **♻️ 自动选择** — 自动检测延迟最低的节点

规则部分固定为 16 条 `RULE-SET`/`GEOIP`/`MATCH`（替换上游内联规则），策略映射：

| 规则集 | 策略 |
| --- | --- |
| reject | ⛔ 广告拦截 |
| proxy / gfw / tld-not-cn / google / telegramcidr | 🚀 选择代理 |
| apple / icloud / direct / applications / private / cncidr / lancidr | DIRECT |
| 兜底 | GEOIP,CN → ❓ 疑似国内，MATCH → 🐟 漏网之鱼 |

想改映射直接编辑 `src/get_clash_subscribe/sources.yaml` 的 `rules`，删掉 `rule_providers` 则回退到上游规则。

## ⚠️ 免责声明

- 链接均来自网络公开资源，仅用于学习研究
- 使用任何代理资源时请务必遵守当地法律法规
- 本工具不提供任何代理服务，不对节点可用性和安全性作任何保证
