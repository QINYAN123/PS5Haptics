# PS5 手柄 · 声音触感（PS5Haptics）

让 PC 上的 PS5 手柄（DualSense，USB 线或 [DS5Dongle](https://github.com/awalol/DS5Dongle) 系接收器，测试版）在**玩游戏、看电影、听音乐**时都用上它的全部能力：握把音圈触感、自适应扳机、手柄扬声器。

作者：[轻言black](https://space.bilibili.com/65980286)（哔哩哔哩） · GitHub：[QINYAN123/PS5Haptics](https://github.com/QINYAN123/PS5Haptics)

## 功能

- **声音转触感**：实时分析游戏 / 影片 / 音乐的声音，把打击、碰撞、爆炸、鼓点变成左右握把的音圈触感，扳机随低频冲击震动。三种风格：游戏、影院、律动。
- **原生透传**：游戏看到一只虚拟 PS5 手柄，游戏自带的自适应扳机、音圈波形、灯条都原样转到你的真手柄上，和 PS5 上的体验一致。
- **手柄扬声器**：
  - 全部游戏声：原声直出播放完整游戏声音，取消人工 EQ 与固定高倍自动增益，支持手动调节 `0.5x–4.0x` 音量增益（默认 `1.0x`），并针对标准 DualSense 与 DualSense Edge 精英手柄分别做硬件安全限幅防爆音。
  - 特殊事件：自带手柄扬声器音效的游戏（如《影之刃零》）直接播放**游戏自己发给手柄扬声器的声音**，和 PS5 一样只在关键时刻出声。
- **三个场景**：游戏 / 影院 / 音乐，各存一套设置，点卡片即时切换；设置改完实时生效。
- **游戏适配**：
  - **v2.4.1《鸣潮 4.0》热修**：修复技能角标误读或短时掉帧导致 L2 声骸、R2 大招阻力消失；略微加强两侧的二段阻力。原生触感优先，隧铠不套用摩托键位。
  - **v2.4.0《鸣潮 4.0》增强版**优先透传每侧原生扳机，空闲侧按声骸或大招就绪状态增加阻力。游戏直连 DualSense 输出 WASAPI 触感时，声音触感平滑降至 45%，技能、协奏和 Boss 提示保持原强度。
  - 《影之刃零》和索尼第一方移植游戏无需安装 Mod，选择「原生透传」即可使用游戏提供的自适应扳机、音圈触感和手柄扬声器。
  - 通用：其他游戏按声音自动生成触感；支持 PS5 手柄的游戏走原生透传。
- **按进程截音**：游戏场景默认让手柄扬声器和声音转震动共用游戏音源，切出游戏后继续锁定该进程。窗口化游戏可加入「我的游戏」，或在「设置 → 声音来源」手动锁定其 `.exe`。按进程截音支持杜比全景声和空间音效。
- **一键修复手柄**：软件崩溃后手柄识别不到时点一下即可恢复（打开软件时也会自动检查）。
- **自由按键映射**：支持标准 PS5 18 键与 DualSense Edge 精英手柄背键（左/右背键）及拓展键（左/右 Fn）自由改键，支持手柄键互换、键鼠录制、同时组合键、顺序连招/连发宏及双键组合触发；支持按识别手柄自动/手动切换示意图并保存。
- **在线更新**：有新版本时软件内提示，一键下载安装。
- **四种界面语言**：中文 / English / 日本語 / 한국어。

### 鸣潮 4.0 · RenoDX HDR 与 DLSS 5 必设

使用无边框窗口，显示 HUD 并将不透明度设为 100%。首次升级默认开启技能图标识别、演出冷却补偿、协奏、战斗感知、Boss 和灯条提示，之后保留手动选择。

- **RenoDX HDR** 开启 Windows HDR，关闭自动 HDR、RTX HDR 和游戏原生 HDR。使用原生 HDR 时关闭或移除 RenoDX。建议 `ToneMapUINits` 为 150–280 nits，软件自动读取 ReShade.ini。设置 `SwapChainGammaCorrection = 2`、`HUDOpacity / StatusTextOpacity / TextOpacity = 100`、`UIVisibility = 1`。
- **DLSS 5** 提前固定分辨率和 DLSS 档位，不叠加 NGX 注入器。RENODX-DLSS 设为 `DirectNeuralRenderingBlockHudless = 0`、`DirectNeuralRenderingUiCorrectionMode = 0`、`DirectNeuralRenderingAutoMask = 1`。多帧生成时将 RenoDX.MFGUnlock 的 `HDRCompatibilityMode` 设为 `2`。

## 下载与使用

到 Releases 下载 `PS5声音触感-版本号.zip`，解压后双击「启动PS5声音触感」。首次运行会自动检查依赖（HidHide、usbip-win2、ViGEmBus），缺什么点一下就装。详细说明见压缩包里的「使用说明.md」。

## 构建

```
python -m venv .venv
.venv\Scripts\pip install numpy scipy pillow pyaudiowpatch hidapi comtypes dxcam onnxruntime onnxocr-ppocrv5 pyinstaller
.venv\Scripts\python -m PyInstaller --noconfirm PS5Haptics.spec
.venv\Scripts\python release\build_release.py
```

## 许可

主程序 MIT（见 `LICENSE`）。虚拟手柄宿主 `viiper_host/` 为 GPL-3.0，作为独立进程运行、只通过本机套接字通信；第三方组件许可见 `licenses/`。本项目与 Sony、库洛游戏、S-GAME 均无关联。

## 赞助支持

本项目完全免费开源，利用业余时间持续维护与适配新游戏。如果这个工具帮到了你、让你的 PS5 手柄在 PC 上更好用，欢迎请作者喝杯咖啡 / 投喂一点 token 回血，感谢每一位大佬的支持！

<div align="center">
  <img src="docs/donate.png" width="260" alt="微信赞赏码（轻言）" />
  <p><sub>微信扫码赞赏 · 随心随意，量力而行 ❤️</sub></p>
</div>

