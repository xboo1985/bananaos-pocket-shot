# bananaos-pocket-shot

当前版本 **v1.1.0**（版本号定义在两个脚本顶部的 `VERSION` 常量）。

通过 SSH 连接 BananaOS 双屏掌机（Anbernic RG DS Plus，aarch64），实时抓取上下两块屏幕，合并成一张纵向拼接的 PNG，保存到本机 `Pictures\pocket` 目录。

提供两个版本：

- **GUI 版** `pocket_shot_gui.py`：带界面，可截图、预览、上下屏互换、打开保存目录；SSH 密钥和保存目录均带「浏览…」按钮选择文件/文件夹。
- **命令行版** `pocket_shot.py`：循环截图，回车再拍，`q` 退出。

## 工作原理

1. 本机通过 SSH（paramiko）登录掌机，把内嵌的设备端脚本推送到 `/tmp/pocket-shot-device-v3.py`。
2. 设备端先以 root 身份挂载 debugfs（BananaOS 开机默认不挂载），再读取 `/sys/kernel/debug/dri/0/state`，解析活跃平面（plane）对应的 DRM 帧缓冲，调用 `libdrm` 导出 dma-buf，`mmap` 读出原始 BGRA 像素。
3. 本机经 SFTP 拉回原始帧，按头信息解码为 RGB，上屏在上、下屏在下纵向拼接，时间戳命名存盘。

### 屏幕映射（DSI 端口）

| Video Port | Connector | 面板 |
| --- | --- | --- |
| `video_port1` | DSI-2 | 上屏（top） |
| `video_port0` | DSI-1 | 下屏（bottom） |

若个别界面上下方向相反，GUI 版勾选「上下屏互换」即可。

## 文件说明

| 文件 | 说明 |
| --- | --- |
| `pocket_shot_gui.py` | GUI 主程序（Tkinter），采集在后台线程执行 |
| `pocket_shot.py` | 命令行循环截图版 |
| `device_shot.py` | 设备端 DRM 抓帧脚本（独立副本，与内嵌逻辑一致） |
| `requirements.txt` | 运行依赖 |

## 环境要求

- 本机：Windows + Python 3.12+（依赖 `paramiko`、`numpy`、`Pillow`，`tkinter` 为标准库）。
- 掌机：BananaOS，已开启 SSH，本机持有对应私钥；设备端仅需 `python3` 与系统 `libdrm`。

## 从源码运行

```bash
pip install -r requirements.txt

# GUI 版
python pocket_shot_gui.py

# 命令行版
python pocket_shot.py
```

默认连接配置（可在界面或源码顶部修改）：

- 主机 `192.168.1.58`，用户 `root`，端口 `22`
- SSH 密钥 `~/.ssh/banana_rgds_id_rsa`
- 保存目录 `~/Pictures/pocket`

## 打包为 Windows exe（无控制台 GUI）

```bash
pip install pyinstaller
pyinstaller --onefile --windowed --name PocketShot-GUI pocket_shot_gui.py
```

产物位于 `dist/PocketShot-GUI.exe`。

## 传输与性能

掌机 SSH 通道带宽较低（约 0.14 MB/s），因此：

- 设备端抓帧后用 `zlib` 压缩像素数据，单条 `exec` 通道回传；首行 JSON 头记录每帧的 `tag / w / h / pitch / bpp / depth / clen`，其后按 `clen` 长度分帧发送压缩块。
- 本地解压后解码为 RGB 并纵向拼接，上下屏之间插入一条 6px 深色分隔带（带一条浅色中轴线），便于区分两块屏幕；SSH 连接在多次截图间复用，断线自动重连。
- 实测两屏压缩后约几十～几百 KB，整次截图约 1～1.5 秒（原先未压缩直传 6MB 需 20 秒以上）。

## 帧格式（解码侧）

32bpp 原始像素为小端 BGRA，`pitch` 为字节数，解码时按 `pitch // 4` 取列，再 `BGRA → RGB`；16bpp 按 RGB565 解析。
