# astrbot_plugin_bili_parser_v2

B站视频解析（彻底重写版）。

- 解析：星之阁优先，失败回退 B 站官方 API
- 卡片：先发封面 + 信息，不等待视频
- 视频：通过 Worker/自建中转或第三方下载代理并行下载，不直接请求 B 站视频 CDN
- 分片失败时保留已收到的数据，用更低的并发和更小的 Range 补片；只在完整时发送

## 指令

```
/bili BV1xxxxxxx
/bili https://www.bilibili.com/video/BV1xxxxxxx
```

## 配置

| 键 | 默认 | 说明 |
| --- | --- | --- |
| `video_proxy` | 空 | Worker/自建中转模板，如 `https://example.workers.dev/?url={url}`；设置后优先于 `proxy_api` |
| `proxy_api` | kukutool | 未配置 `video_proxy` 时使用的下载代理接口 |
| `threads` | 4 | 首轮最大并发数（1–128）；持续遇到 504 时可先调到 4–8 |
| `send_video` | true | 是否发视频 |
| `send_cover` | true | 是否发封面 |
| `template` | 见默认 | 卡片模板 |
| `show_error` | false | 解析失败是否提示 |

## 说明

代理接口需满足：

```
POST <proxy_api>
{"url": "<B站直链>", "sourceUrl": "<视频页>", "type": "video"}
→ {"url": "<可下载地址>"}
```

下载前用 Range 确认视频大小；单字节探测失败时可试 4 KiB，再尝试不同来源的播放地址（仍走配置的中转，不直接从 B 站 CDN 下载）。下载结果会校验总长度和 MP4 文件头，不完整不会发送。
