---
name: merge-split-video
description: "把按序号切开的视频分段合并成一个完整文件。用户给出本地下载目录、飞书分段、part-01/part-02，或要求把切开的 mp4 合在一起时使用。"
---

# 合并分段视频

把同一条视频的多个分段，按文件名里的序号拼回一个完整文件。默认用 ffmpeg **流复制**（`-c copy`），不重新编码，画质不变。

这次 Fiber Optics 视频就是这样合的：`Fiber-Optics-1080p-part-01.mp4` … `part-18.mp4` → 一条 1080p mp4。

## 什么时候用

- 用户说「把他们合在一起」「合并分段」「part 合成一个视频」
- 目录里有 `*-part-01.mp4`、`*-part-02.mp4` 这类文件
- 飞书单文件上限导致视频被切开后，用户已经下载到本地

## 前置条件

本机需要：

- `ffmpeg`
- `ffprobe`
- `python3`（Windows 上也可以是 `python`）

先检查：

```bash
ffmpeg -version
ffprobe -version
python --version
```

缺 ffmpeg 时先安装，不要改用会重新编码的合并方式，除非流复制失败。

## 执行步骤

1. 确认分段目录。用户如果给了 Windows 路径，例如 `D:\Downloads\fiber-opitics`，就在那个目录操作。
2. 列出分段，确认文件名带序号，并且数量完整。缺段就停下来告诉用户缺哪几个，不要硬合。
3. 运行合并脚本：

```bash
python .cursor/skills/merge-split-video/scripts/merge_split_video.py "D:\Downloads\fiber-opitics"
```

指定输出文件：

```bash
python .cursor/skills/merge-split-video/scripts/merge_split_video.py "D:\Downloads\fiber-opitics" --output "D:\Downloads\fiber-opitics\Fiber-Optics-1080p.mp4"
```

文件名不符合 `part-数字` 时，用 glob：

```bash
python .cursor/skills/merge-split-video/scripts/merge_split_video.py "./parts" --pattern "Fiber-Optics-1080p-part-*.mp4"
```

4. 脚本会自动：
   - 按序号排序，避免 `part-10` 排在 `part-2` 前面
   - 生成 concat 列表
   - 执行 `ffmpeg -f concat -safe 0 -i concat.txt -c copy -movflags +faststart`
   - 用 ffprobe 检查时长、分辨率，并解码前 2 秒确认能播放
5. 把合并后的路径、时长、分辨率、大小告诉用户。

## 手工等价命令

没有 Python 时，可以手写 concat 列表再合并。分段文件名需要零填充序号，例如 `part-01`、`part-02`，这样按文件名排序才不会把 `part-10` 排到 `part-2` 前面。

Windows PowerShell：

```powershell
cd D:\Downloads\fiber-opitics
Get-ChildItem Fiber-Optics-1080p-part-*.mp4 |
  Sort-Object Name |
  ForEach-Object { "file '$($_.Name)'" } |
  Set-Content concat.txt -Encoding ascii
ffmpeg -f concat -safe 0 -i concat.txt -c copy -movflags +faststart Fiber-Optics-1080p.mp4
ffprobe -v error -show_entries format=duration,size:stream=codec_type,width,height -of default=noprint_wrappers=1 Fiber-Optics-1080p.mp4
```

macOS / Linux：

```bash
cd /path/to/parts
printf "file '%s'\n" Fiber-Optics-1080p-part-*.mp4 > concat.txt
ffmpeg -f concat -safe 0 -i concat.txt -c copy -movflags +faststart Fiber-Optics-1080p.mp4
```

## 规则

- 分段必须来自同一条视频，编码和分辨率要一致。
- 优先 `-c copy`。只有 copy 失败时才重新编码，并先告诉用户。
- 不要把合并结果再切回去，除非用户要求。
- 合并完成后删掉临时 `concat.txt`，保留原始分段，除非用户要求删除。
- 如果当前环境访问不到用户给出的本地盘符，明确说明，并给出上面的本地命令；不要假装已经写进那个目录。
- 同目录里的字幕文件原样保留。上传飞书时，字幕和合并前后的视频放在一起，不要只传视频。
