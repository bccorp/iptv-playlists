# IPTV Playlists

每天自动汇聚、清洗并刷新 IPTV 播放列表，生成可直接导入 IPTV 播放器的 m3u 订阅地址。

## 功能

- **汇聚 6 个上游信源**：`iptv-org/iptv`、`vbskycn/iptv`、`hujingguang/ChinaIPTV`、`zhi35/iptv`、`CCSH/IPTV`、`akiralereal/iptv`
- **按地区分流**：`cn.m3u`（中国）、`asia.m3u`（亚洲）、`eu.m3u`（欧洲）、`us.m3u`（北美），其他地区丢弃
- **树状目录**：国内按「央视 / 卫视 / 港澳台 / 省台 / 市台 / 数字付费 / 类型频道」，国外按「洲 / 国家」，通过 `group-title` 中的 `/` 分隔
- **台名规范化**：`CCTV1`、`CCTV-1 (720p)`、`CCTV1 HD` 归并为同一个 `CCTV-1`，同一频道的不同画质线路互为备份
- **多源备份与排序**：实测可用 > 近期验证 > 历史可用 > 未验证，同档内按时延、画质排序
- **链路验证**：连接超时 5 秒判为失效；HLS 要求能取到 playlist 和首个视频分片，DASH 要求能取到 MPD
- **必保频道覆盖检查**：央视 1–17 / 5+ / 4K / 8K 与 33 家省级卫视每天核对，缺台会打印在运行日志与 `scripts/coverage.json`
- **EPG 嵌入**：在 `#EXTM3U` 中写入 `x-tvg-url`；国内使用 112114 + epg.pw 大陆/港澳台 XMLTV，并按频道名把 `tvg-id` 预对齐到 EPG channel id，境外使用 epgshare01 分区域 XMLTV

## 分组结构

```
中国/央视/综合        CCTV-1 … CCTV-17、CCTV-5+
中国/央视/超高清      CCTV-4K、CCTV-8K
中国/央视/国际        CGTN 各语种
中国/教育台           CETV-1 … CETV-4
中国/卫视/省级        北京卫视 … 兵团卫视（按行政区划序）
中国/卫视/其他        厦门/海峡/延边/三沙/南方/大湾区/农林/康巴/安多等
中国/港澳台/香港      凤凰、TVB、ViuTV…
中国/港澳台/台湾
中国/港澳台/澳门
中国/省台/<省>
中国/市台/<省>/<市>
中国/数字付费         CHC、风云、睛彩、第一剧场…
中国/类型频道/…       体育、少儿卡通、影视剧、纪录、戏曲、音乐
中国/其他             无地域线索的轮播源（剧集、明星专辑等）
```

分组规则：**先判断「是什么台」（央视/卫视/港澳台/教育/付费）→ 再判断「在哪」（省/市）→ 最后才是「播什么」（类型）**。认不出来的进 `中国/其他`，不再冒充「中央」。

## 线路状态

每条线路带一个状态，写在 `# 备份N` 注释里，排序也按它来：

| 状态 | 含义 | 来源 |
|---|---|---|
| 实测可用 | 本轮验证通过，注释里带真实时延 | `validation_results_*.jsonl` |
| 近期验证 | 白名单内且在 TTL（默认 7 天）以内 | `validated_urls.json.gz` |
| 历史可用 | 白名单内但已过期，保留但排在后面 | 同上 |
| 未验证 | 没进过白名单；保留在最后，每个频道最多 `MAX_UNVERIFIED` 条 | — |

白名单不再当硬门禁：不在白名单里的线路不会被丢弃，只是排到同频道最后。

## 文件说明

| 路径 | 说明 |
|---|---|
| `cn.m3u` | 中国区订阅（含未验证兜底线路，按状态排序） |
| `cn.verified.m3u` | 中国区严格版：只保留有过验证记录的线路（等价于此前的 `cn.m3u` 口径） |
| `asia.m3u` / `eu.m3u` / `us.m3u` | 其余分区订阅文件 |
| `validated_urls.json.gz` | 已验证可用的 URL 白名单（每日刷新） |
| `validated_urls.meta.json` | 白名单生成时间，用于 TTL 判断 |
| `blocked_hosts.json` | 通配回吐主机黑名单（`audit_hosts.py` 生成），这些主机上的线路一律剔除 |
| `scripts/aggregate.py` | 抓取 6 个仓库、分类去重、生成分组 |
| `scripts/cn_groups.py` | 国内台名规范化 + 分组规则（央视/卫视/港澳台/省市/类型） |
| `scripts/geo.py` | 国家/省/市映射表，含拼音城市与区县别名 |
| `scripts/validate.py` | 并发链路验证：连通性 + 内容体检（假活源、同流去重），记录时延 |
| `scripts/finalize.py` | 线路分档、排序、嵌入 EPG、输出 m3u、必保覆盖统计 |
| `scripts/update_whitelist.py` | 把本轮验证结果写回白名单 |
| `scripts/audit_hosts.py` | 审计候选主机，把通配回吐站点写进 `blocked_hosts.json` |
| `scripts/check_m3u.py` | 输出文件结构自检 + 必保频道覆盖检查 |
| `.github/workflows/update.yml` | 定时任务与自动提交 |

## 自动刷新

workflow 在 **UTC 09:00（北京时间 17:00）** 每天运行一次；推送 `scripts/**`、workflow、`validated_urls*.json*` 或 `requirements.txt` 时也会自动触发一次。自动提交带 `[skip ci]`，不会造成循环。

由于 GitHub 官方 runner 在境外，用它验证中国内地 IPTV 源会误杀大量可用线路，因此默认使用 `baseline` 模式：不实时验证中国源，改用仓库内的白名单做「已知可用」参考。可在仓库 Variables 中设置 `VALIDATION_MODE` 切换：

- `baseline`（默认）：使用 `validated_urls.json.gz`，最稳
- `overseas`：只验证亚洲 / 欧洲 / 北美，中国源不验证
- `full`：全量验证（中国源会大量误杀）
- `skip`：不验证，会保留失效链接

`overseas` / `full` 模式会把本轮验证结果写回 `validated_urls.json.gz`（`full` 为整体重建），白名单因此能自我更新；`validated_urls.meta.json` 记录生成时间，超过 `WHITELIST_TTL_DAYS`（默认 7 天）的条目会降级为「历史可用」而不是继续当成已验证。

若需每天全量准确验证，建议把 workflow 的 `runs-on` 改为部署在中国大陆的 `self-hosted` runner。

### 线路体检：能播 ≠ 播的是这个台

有一类源不是"失效"而是"假活"：HTTP 200、playlist 结构合法、客户端确实能出画面，但所有台名指向同一路流，画面往往是推广片或广告循环。`validate.py` 除了连通性，还会拦掉这几种：

| 判定 | 命中条件 | 典型成因 |
|---|---|---|
| `bad-host(catchall)` | 对该主机随便请求一个不存在的 `*.m3u8`，仍返回合法 playlist | 废弃/未配置的转发面板，vhost 把所有路径映射到同一份滚动 playlist |
| `playlist-loop(n)` | 分片位置连续 `n` 次返回 playlist，始终拿不到媒体 | 同上，或 CDN 链式 playlist 中断 |
| `segment-too-small(Nb)` | 分片小于 `VAL_MIN_SEG` 字节 | 用几百字节的占位页冒充 `.ts` |
| `segment-not-media(...)` | 分片既没有 TS 同步字节，也不是 fMP4/音频 | 错误页、JSON、跳转页 |
| `shared-stream(kch)` | 不同频道名的首个分片内容指纹相同 | 同一路流被贴上多个台名 |

`shared-stream` 只在**跨频道**时生效：同一频道的多条备份线路命中同一路流属于正常情况，不会被误判。

每轮体检会写出 `scripts/validation_stats_<mode>.json`（失败原因分布、探测到多少台通配主机）和 `scripts/stream_duplicates_<mode>.json`（哪些台名共用了一路流），这两个文件只用于排查，不提交。

### 主机黑名单：blocked_hosts.json

上面这些判定只在**真的跑了 `validate.py`** 的模式（`full` / `overseas`）下生效。仓库默认的 `baseline` 模式不跑验证，只按 `validated_urls.json.gz` 排序，所以坏站点会继续留在清单里（也会进 `cn.verified.m3u`）。

为了让坏站点在任何模式下都进不来，`scripts/audit_hosts.py` 会独立审计候选主机并维护 `blocked_hosts.json`：对**同一主机用两个不同的随机文件名**各请求一次，两次都返回 200 + 可解析且至少含一个分片的 m3u8，才认定该主机是通配回吐站点。`finalize.py` 会直接剔除这些主机上的所有线路，`cn.m3u` 和 `cn.verified.m3u` 都生效。

workflow 在聚合之后就会跑这一步，结果随每日提交一起更新；主机恢复正常后，下一次审计不再命中，会自动从名单里移除。

误伤时把主机名加进 `blocked_hosts.json` 的 `allow` 数组即可（`allow` 里的主机永不拉黑）。

可用环境变量（workflow 里已给默认值）：

| 变量 | 默认 | 作用 |
|---|---|---|
| `KEEP_UNVERIFIED` | `1` | 保留未验证线路（`0` 则退回只输出验证过的线路） |
| `MAX_UNVERIFIED` | `3` | 每个频道最多保留几条未验证线路 |
| `WHITELIST_TTL_DAYS` | `7` | 白名单有效期 |
| `COVERAGE_GATE` | `warn` | 设为 `enforce` 时，必保频道缺失会让 CI 失败 |
| `VAL_CATCHALL` | `1` | 每台主机发一个随机路径探针，识别通配回吐站点 |
| `VAL_MIN_SEG` | `4096` | 分片小于该字节数视为占位页，判为不可用 |
| `VAL_SDT` | `0` | 解析 TS 的 SDT 台名，只记录不否决；每条要多下约 0.5MB |

## 订阅地址

仓库为公开仓库，播放器直接填 raw 链接即可（把 `<owner>` / `<repo>` 替换为实际值）：

```
https://raw.githubusercontent.com/<owner>/<repo>/main/cn.m3u            # 完整版（含未验证兜底）
https://raw.githubusercontent.com/<owner>/<repo>/main/cn.verified.m3u   # 严格版（只留验证过的线路）
https://raw.githubusercontent.com/<owner>/<repo>/main/asia.m3u
https://raw.githubusercontent.com/<owner>/<repo>/main/eu.m3u
https://raw.githubusercontent.com/<owner>/<repo>/main/us.m3u
```
若播放器缓存，可在末尾追加 `?t=20260101` 之类的参数强制刷新。

## xTeVe 自动匹配

在 xTeVe 的 XMLTV 菜单添加以下源（与 m3u 内嵌的 `x-tvg-url` 一致），未分配频道会自动按 `tvg-id == channel id` 匹配：

```
https://gitee.com/taksssss/tv/raw/main/epg/112114.xml.gz
https://gitee.com/taksssss/tv/raw/main/epg/epgpw_cn.xml.gz
https://gitee.com/taksssss/tv/raw/main/epg/epgpw_hk.xml.gz
https://gitee.com/taksssss/tv/raw/main/epg/epgpw_tw.xml.gz
```
已有 active 映射不会被覆盖；如需让旧频道重新匹配，在 Mapping → Bulk Edit 中取消激活并清空分配，再触发更新重建。`tvg-id-orig` 保留了原始 id 便于核对。

## 说明

- GitHub 定时任务可能延迟数分钟；仓库连续 60 天无活动会自动停用调度。
- raw 链接有约几分钟的 CDN 缓存，刚刷新后可能不会立刻生效。
- `cn.m3u` 含未验证兜底线路（同一频道的实测线路永远排在前面），在意纯净度请用 `cn.verified.m3u`。
- 本项目仅聚合公开信源，不提供任何内容托管；请遵守所在地法律法规。