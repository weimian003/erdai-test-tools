# 二代测试工具

面向机器人导航测试的 Windows 桌面工具，通过 SSH 集成导航数据录制、电脑录屏、资源监控、脚本测试和文件传输。

[下载便携版](https://github.com/weimian003/erdai-test-tools/releases) · [更新日志](CHANGELOG.md)

> 下载以 Releases 中实际发布的文件为准。便携 EXE 内置 Python、录屏引擎、绘图库和测试脚本，无需另外配置源码环境。

## 功能

| 功能 | 内容 |
| --- | --- |
| SSH 连接 | 密码、私钥和 SSH Agent 认证，主机指纹管理。 |
| 导航录制 | 调用远端录制器，支持通信域、点云和混淆话题配置，结束后核验关键消息。 |
| 电脑录屏 | 默认 1080p、30 fps、自动编码、均衡画质；保存 MP4，支持后台录制、系统声音和鼠标指针。 |
| 脚本测试 | 导航到点精度、巡航到点精度、巡航路线偏离；自动上传脚本并下载结果图片。 |
| CPU 与内存 | 实时曲线、进程排行和阈值事件，生成可离线查看的报告与原始数据包。 |
| 文件与命令 | 上传、下载文件或目录，拉取测试数据，执行快捷或自定义命令。 |
| 快捷挂件 | 置顶小窗快速启停任务，显示计时和资源状态。 |

## 使用要求

- **本机**：Windows 10 1903 或更新版本 / Windows 11，Intel 或 AMD 64 位设备，已安装 WebView2 Runtime。
- **远端**：可通过 SSH 访问的 Linux 设备，具备输出目录的读写权限。
- **导航录制**：远端已安装 ROS 2、导航环境及 `nav2_test_recorder`；混淆话题由设备自带的映射工具解析。
- **脚本测试**：远端具备对应脚本所需的 Python 3、ROS 2 和绘图依赖。

工具不会自动安装远端 ROS 或系统依赖，也不会自动启动导航。独立电脑录屏不需要 SSH 连接。

## 快速开始

1. 从 Releases 下载便携版，双击 `二代测试工具.exe`。
2. 在“后台连接”填写主机地址、端口和认证信息，首次连接确认主机指纹。
3. 在“环境与设置”配置远端环境、脚本部署目录及本机保存位置。
4. 在“测试工作台”配置通信域、录制标签和远端数据目录，然后选择要执行的任务。

升级时关闭旧程序，再打开新版 EXE，原有用户配置和结果索引会保留。便携版不需要在 EXE 旁放置 `scripts/` 或源码目录，也不自动创建桌面快捷方式。

### 配置 ROS 环境

加载 ROS 环境的任务使用交互式登录 Bash，与普通 SSH 终端一样读取登录配置及其加载的 `.bashrc`，再执行前置命令。设备已在启动配置中设置的 DDS 和消息包路径会继承，无需重复填写。默认前置命令为：

```bash
source /opt/ros/jazzy/setup.bash
source /opt/nerva_nav/install/setup.bash
```

工作区路径应按设备调整。只有终端启动配置未设置 DDS、且部署确实需要指定时，才在前置命令中补充，例如：

```bash
export RMW_IMPLEMENTATION=rmw_cyclonedds_cpp
export CYCLONEDDS_URI=file:///path/to/cyclonedds.xml
```

软件不再默认指定 DDS 实现、XML 路径或发现范围，也不会自动修改设备配置。自定义前置命令仍可显式覆盖这些变量。

`ROS_DOMAIN_ID` 在工作台单独设置，默认 `10`，应与导航后台一致。加载 ROS 环境的任务会导出该设置，不会继承另一个 SSH 终端中临时执行的 `export`。

### 常用流程

| 任务 | 操作 |
| --- | --- |
| 导航数据录制 | 点击“开始导航录制”，执行导航测试，结束时点击一次停止按钮并等待保存，再从“文件传输”拉取数据。 |
| 电脑录屏 | 点击“开始录屏”，可最小化继续录制；停止后播放视频或打开录屏目录。 |
| 脚本测试 | 选择脚本与结束方式，运行后手动停止或等待定时结束，自动收集并显示结果图片。 |
| 资源监控 | 连接后台后点击“开始监控”，停止后查看本机生成的 `report.png` 和 `data.zip`。 |
| 快捷挂件 | 点击“缩小为快捷挂件”；普通最小化只收进任务栏，恢复主窗口后挂件自动收起。 |

脚本结果图片在测试结束后生成，已下载结果支持离线查看。下载失败可重新下载本次结果，不会重复执行脚本。

### 导航录制说明

- 支持先录制、后执行导航测试。关键话题暂时没有发布者时会提示并继续，不代表已经录到有效数据。
- 默认检查 `/FollowPath/refiner_timing` 和 `/controller_server/FollowPath/nmpcc_diagnostics`，同时识别明文名与设备映射后的混淆名；必需话题可在“环境与设置”修改。
- “附加必需节点”默认留空，可按部署填写。环境、映射或显式节点要求检查失败时不会启动录制。
- 停止后检查本次 bag 数据文件和关键话题消息数。关键消息缺失时显示失败并保留数据；核验通过不保证全部话题和采样频率完整。
- 导航数据与电脑录屏并行采集，不是硬件时间同步。CPU/内存监控不会向导航任务发送停止信号。

## 数据保存

| 内容 | 位置 |
| --- | --- |
| 导航数据 | 远端数据目录，可在工作台修改。 |
| 本机录屏 | 默认当前用户的 `Videos/NavTestDesk/`。 |
| 测试结果与资源报告 | 默认当前用户的 `Documents/NavTestDesk/Reports/`。 |
| 配置、主机指纹与结果索引 | `%LOCALAPPDATA%/NavTestDesk/`。 |
| 运行日志 | `%LOCALAPPDATA%/NavTestDesk/logs/`。 |

录屏、测试结果与远端输出路径可在软件中配置。删除本地图片后，历史记录会标记为已删除或移动，不影响软件启动。

## 开发与构建

源码运行推荐 Python 3.13，并需要 WebView2。构建原生录屏模块还需要 Visual Studio 2022 C++ Build Tools 和 Windows SDK。

```powershell
python -m pip install -r requirements.txt
./prepare_scripts.ps1
./native/build.cmd
python main.py
```

构建便携版及执行检查（单元测试另需 `PyYAML` 和 `opencv-python`）：

```powershell
./build.ps1
python -m pip install PyYAML opencv-python
python -B -m unittest discover -s tests -p 'test_*.py'
python -B tests/check_package.py
```

V1.2.5 便携版输出到 `dist/v1.2.5/二代测试工具.exe`。部署脚本直接来自本仓库 `scripts/`，不依赖上级目录；修改脚本后需重新构建 EXE。

### 目录结构

```text
navdesk/        桌面后端、SSH、录屏、监控与结果管理
web/            主界面和快捷挂件
scripts/        远端测试与录制核验脚本
native/         原生录屏模块及第三方源码
assets/         应用图标与资源
tests/          单元测试、界面测试与打包检查
build.ps1       便携版构建入口
```

## 安全与限制

- 不保存 SSH 密码或私钥口令。已保存主机的指纹变化默认自动更新，仅建议在可信测试内网使用；严格核验时在设置中关闭。
- 停止任务后应等待退出和保存完成。SSH 断线后需重新连接并确认远端状态，工具不会自动重连或重复启动任务。
- 上传和下载不覆盖同名文件；下载导航数据前应先停止录制。自定义命令会直接在远端执行，请核对目标设备和命令内容。
- 录屏没有内置时长限制，实际受磁盘和系统资源限制；锁屏、睡眠或显示器变化可能结束录制。挂件也可能出现在录屏中。
- 程序尚未签名，部分系统策略可能拦截运行。请遵循所在组织的软件使用规范，不要关闭系统安全保护。

## 第三方与许可

- 录屏基于 [wcap](native/vendor/wcap/README.md)，集成说明见 [native/NOTICE.md](native/NOTICE.md)，许可证见 [wcap/LICENSE](native/vendor/wcap/LICENSE)。
- 界面图标使用 Lucide，许可证见 [LUCIDE-LICENSE.txt](assets/LUCIDE-LICENSE.txt)。
- 项目尚未设置整体开源许可证，第三方组件遵循各自许可证。

## 发布

便携 EXE 通过 GitHub Releases 分发，不提交到源码仓库。发布前执行测试和打包检查，确认目标设备可用后上传 EXE 及 SHA256 校验信息，并更新版本状态。

不要提交密码、私钥、真实测试数据或内部运行日志。推送源码不会自动更新 Releases 下载文件。
