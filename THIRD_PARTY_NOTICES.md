# Third-party notices

运行时代码只使用 Python 标准库；仓库不包含第三方源码、图标、图片或预编译二进制文件。

GitHub Release 使用 **PyInstaller 6.21.0** 构建 Windows EXE。PyInstaller 本体采用 GPL 2.0-or-later，并提供 bootloader exception，允许把 bootloader 嵌入组合程序并分发，而不会把该组合程序强制变更为 GPL。项目源码继续采用 MIT License。

- 官方许可证说明：https://pyinstaller.org/en/stable/license.html
- 官方许可证文本：https://github.com/pyinstaller/pyinstaller/blob/develop/COPYING.txt

GitHub Actions 中的 `actions/checkout`、`actions/setup-python`、`actions/upload-artifact` 和 `actions/download-artifact` 仅在 CI/构建环境运行，不进入发布的程序。
