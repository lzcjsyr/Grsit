# 万物成片（Grist）双端商业打包与发布手册

本手册用于构建面向小红书 / 闲鱼交付的 **Windows 64位（`.exe`）** 与 **macOS Apple Silicon（`.dmg`）** 正式安装包。

---

## 一、构建前检查清单

1. **确认分支与版本号**：
   - 核对 `package.json`、`src-tauri/Cargo.toml`、`src-tauri/tauri.conf.json` 中的版本号一致（当前为 `1.0.0`）。
2. **确认无版权争议素材**：
   - `engine/music/` 中只放入 CC0 无版权或已购商用授权的音乐文件（如未准备，保持目录为空，用户可在软件内自行添加音乐）。
   - 确认 `runtime/requirements.lock` 中无 AGPL 依赖（已将 `pymupdf` 替换为 BSD-3-Clause 许可的 `pypdf`）。
3. **确认内置说明与协议完整**：
   - `docs/commercial/EULA.txt`（最终用户许可协议）
   - `runtime/THIRD_PARTY_NOTICES.md`（开源组件声明）

---

## 二、方式 A：GitHub Actions 一键云端双端打包（推荐，无需同时拥有两台电脑）

本仓库已配置手动触发的双端构建工作流：`.github/workflows/release-installers.yml`。

1. 将当前分支推送到 GitHub，并推送一个 `v*` 标签直接触发构建（无需合并到 `main` 分支）：
   ```powershell
   git tag v1.0.0
   git push origin v1.0.0
   ```
   （若本工作流已合并到 `main`，也可在 GitHub 仓库 → **Actions** → **Build Release Installers (Win64 + macOS arm64)** 中点击 **Run workflow** 手动触发。）
4. 等待约 15–25 分钟，工作流会自动创建一个 **Draft Release（草稿发布页）**，并在 `windows-latest` 和 `macos-latest`（Apple Silicon）上并行完成：
   - 运行 `npm ci` + `npm run stage`（下载并校验 Python / Node / Chrome / FFmpeg + 冒烟测试）
   - 运行前端测试、后端测试与 Rust 单元测试
   - 执行正式打包并将双端安装包上传到 Draft Release（单文件支持最高 2 GB，不占用 Actions 500 MB 存储配额）
5. 运行完成后，打开 GitHub 仓库右侧 **Releases** → 进入对应版本的 **Draft** 页面直接下载：
   - `Grist-Wanwuchengpian-v1.0.0-win64-setup.exe` 与 `SHA256SUMS-win64.txt`
   - `Grist-Wanwuchengpian-v1.0.0-macos-arm64.dmg` 与 `SHA256SUMS-macos-arm64.txt`
   - `EULA.txt` 与 `THIRD_PARTY_NOTICES.md`
   （下载后可按下方第四节目录规范重命名为中文文件名再上传网盘交付。）

---

## 三、方式 B：本机打包命令

### Windows 10/11 64位

前置环境：Node.js 22+、Rust（stable MSVC 工具链）、Visual Studio C++ Build Tools、NSIS（Tauri 首次打包时会自动下载 NSIS）。

```powershell
npm ci
npm run stage
npm test
cargo test --manifest-path src-tauri/Cargo.toml
npm run desktop:build
```

产物位置：`src-tauri/target/release/bundle/nsis/Grist_<version>_x64-setup.exe`（可重命名为 `万物成片_v1.0.0_Win64安装程序.exe` 后上传网盘）。

### macOS（Apple Silicon M1/M2/M3/M4）

前置环境：macOS 14+（Apple Silicon）、Xcode Command Line Tools、Node.js 22+、Rust（stable）。

```bash
npm ci
npm run stage
npm test
cargo test --manifest-path src-tauri/Cargo.toml
npm run desktop:build
```

产物位置：`src-tauri/target/release/bundle/dmg/Grist_<version>_aarch64.dmg`（`clean-bundle.mjs` 已自动执行 LZMA 压缩，可重命名为 `万物成片_v1.0.0_Mac_M芯片.dmg` 后上传网盘）。

---

## 四、网盘交付目录组装规范

建议同时上传 **夸克网盘** 与 **百度网盘**，Windows 与 macOS 分目录存放，防止买家下错：

```text
万物成片_v1.0.0_正式交付包/
├── 00_安装前必读（飞书最新教程链接）.txt
├── 01_Windows_64位版/
│   ├── 万物成片_v1.0.0_Win64安装程序.exe
│   └── SHA256SUMS.txt
├── 02_Mac_M芯片版/
│   ├── 万物成片_v1.0.0_Mac_M芯片.dmg
│   └── SHA256SUMS.txt
├── 03_用户许可协议与开源声明/
│   ├── EULA.txt
│   └── THIRD_PARTY_NOTICES.md
└── 04_示例项目与爆款模板（省心版与旗舰版附赠）/
```

---

## 五、上架前裸机验收清单

### Windows 64位裸机测试（未装 Python / Node / Git）
- [ ] 双击安装程序，出现简体中文向导与《用户许可协议》页面，默认安装到当前用户目录成功
- [ ] 首次启动后界面自动为简体中文，窗口标题显示「万物成片」
- [ ] 点击左下角「系统检查」，Python / Node / Chrome / FFmpeg / FFprobe 全部通过
- [ ] 仅填写 DeepSeek + 火山引擎（Seedream + 字节 TTS），完成一条 3:4 竖屏带金句开场成片及封面导出

### macOS M 芯片裸机测试
- [ ] 拖入「应用程序」文件夹，按说明书执行首次未签名放行（右键打开或 `xattr -cr`）后成功启动
- [ ] Finder / 程序坞 / 菜单栏显示为「万物成片」
- [ ] 点击「系统检查」全部通过，并验证一次标准合成出片流程
- [ ] （可选）验证步骤 3「本地克隆 · VoxCPM2」一键安装引导入口正常
