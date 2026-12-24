# anime-downloader

输入片名，把动漫剧集保存成本地 mp4 的 Python 脚本（重写 2025 年丢失的旧版）。

## 准备

需要 [uv](https://docs.astral.sh/uv/)、Google Chrome 和 ffmpeg（`brew install ffmpeg`）。依赖由 `uv run` 自动安装。

## 网页版

```
uv run app.py
```

会自动打开 http://127.0.0.1:8765 ，可以搜索、选集、看下载进度、直接在页面里看已下载的集数（记住进度，自动接下一集）。只有本机能访问，按 Ctrl+C 退出。
首页会显示网站的热播榜、最近更新和猜你喜欢，默认只推荐动漫。“分类”页可以按分类、地区、语言、年份和状态找片，和网站上的一样。在“设置”里可以改类型、地区和榜单，设置保存在 `settings.json`（不进 git）。
搜索失败时，可以点“去酷播搜”在网站上找。

## 命令行用法

```
uv run download.py "鬼灭之刃" --list             # 只看有哪些集
uv run download.py "鬼灭之刃" --episodes 1-3     # 下载 1 到 3 集
uv run download.py "鬼灭之刃" -e 1-3,8 --pick 1  # 直接选第 1 个搜索结果
uv run download.py "鬼灭之刃" -e all             # 全部
```

保存在 `downloads/片名/`（已在 `.gitignore` 里，不会进 git），可以用 `--output` 改位置。已有的集数会跳过，所以失败后重新运行同一条命令就会只补缺的。

## 工作方式

1. 搜索接口：片名 -> 剧
2. 后台 Chrome 打开播放页，读取完整剧集列表（搜索接口会漏掉长列表中间的集数）
3. 打开每一集的播放页，读取播放器自己加载的 m3u8。请求签名由网页生成，脚本不涉及算法
4. 并行下载分片，合并成 mp4，核对时长后才保存

只能下载未登录时能看的内容和清晰度，不支持加密视频。

## 网站换域名时

改 `config.toml` 里的 `domain`。

## 测试

```
uv run pytest
```
