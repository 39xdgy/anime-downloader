# 让 coding agent 帮你跑起来

把下面整段复制给 Claude Code、Codex、Cursor 等能在你电脑上执行命令的 agent。目前只在 macOS 上测试过。

```text
帮我在这台电脑上把 anime-downloader 跑起来：https://github.com/39xdgy/anime-downloader
这是一个本地网页应用，用来搜索、下载和观看动漫。只要跑起来，不要改代码。

1. 如果当前目录不是这个项目，先 git clone 再进去。没有权限就停下来告诉我。
2. 读 README.md。
3. 检查有没有 uv、Google Chrome、ffmpeg 和 ffprobe。缺的列出来，问过我再装（macOS 用 Homebrew）。
   Python 和依赖由 uv 处理，不用手动 pip install，也不用 playwright install，程序直接用装好的 Chrome。
4. 运行 uv run pytest，应该全部通过。
5. 运行 uv run download.py "鬼灭之刃" --pick 1 --list，能列出集数就说明网站连得上。这一步不会下载视频。
   连不上时，先看 config.toml 里的 domain 是不是过期了，把情况告诉我，不要自己猜新域名。
6. 在后台运行 uv run app.py --no-open，确认 http://127.0.0.1:8765 能打开。
   端口被占用就加 --port 8766，不要关掉别的程序。
7. 最后告诉我：网页地址、怎么停止、下次用什么命令启动。

注意：
- 不要替我下载视频，也不要打开“局域网访问”，这些我自己在网页里操作。
- AI 版是可选的，需要装好并登录 Claude Code，或者有本机模型。没有也能用经典版，不用为它装东西，也不要向我要密钥。
- 不是 macOS 的话先提醒我：删除功能用的是 macOS 的废纸篓，在别的系统上用不了。
- 哪一步失败，就给我看原始报错和你的判断，不要跳过。
```
