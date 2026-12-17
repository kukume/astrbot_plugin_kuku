# astrbot_plugin_kuku

AstrBot 多平台内容解析与实用工具插件。

## 指令

下表使用 `/` 作为示例唤醒前缀，实际以前台配置为准。

| 指令 | 功能 |
| --- | --- |
| `/xhh 链接`、`/heybox 链接` | 小黑盒帖子解析 + 评论 |
| `/xhs 链接` | 小红书解析 + 评论（可直接粘贴整段分享文案） |
| `/x 链接`、`/twitter 链接` | X / Twitter 推文解析 + 评论 |
| `/ns 链接`、`/ld 链接`、`/v2ex 链接` | NodeSeek、Linux.do、V2EX 帖子截图 + 评论 |
| `/bv BV号或链接` | B 站视频下载 |
| `/dy 链接` | 抖音视频下载 |
| `/epic` | Epic 免费游戏 |
| `/rate 20USD to CNY [v\|m]` | Visa / Mastercard 汇率查询（默认 Visa） |
| `/bin 622202` | 银行卡 BIN 查询 |
| `/bgp AS15169` | BGP 路径图 |
| `/icp qq.com`、`/备案 qq.com` | ICP 备案查询 |
| `/whois example.com`、`/whoisf example.com` | 域名 Whois 摘要或原文 |
| `/ygo 青眼白龙` | 游戏王查卡 |
| `/my`、`/world` | 摸鱼日历、每日早报 |
| `/st` | 随机图片 |

## X / Twitter

推文页把完整数据以 **React Server Components** 的形式内嵌在 HTML 的 `<script>` 里，
纯 HTTP 就能拿到，**不需要 cookie、不需要浏览器、不需要 GraphQL 签名**：

```js
$R[39]={kind:1,requestId:1,key:"L4cB5UHNoH3-RjFtwlfluw{...}",...}
```

里面是完整的 GraphQL 响应，`"__typename":"TimelineTweet"` 标记每条推文：

```
tweet_results.result
  ├─ core.user_results.result.core { name, screen_name }
  ├─ details { full_text, created_at_ms }
  ├─ counts { favorite_count, reply_count, retweet_count, quote_count }
  └─ media_entities2[] { media_url_https, type }
```

解析时按大括号配对提取 JSON（`_slice_object`），不能用正则整段匹配——
`full_text` 里可能含 `{}` 和转义引号。

**未登录时服务端只内嵌前 3 条评论**，这是产品设计不是反爬。
想要全部评论必须登录，且需要 `x-client-transaction-id` 动态签名，
目前没有可靠的纯 HTTP 方案。所以插件只展示内嵌的这几条。