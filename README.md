# Godox V860IIN V1.9 / Nikon Z6III Sync Fix

这是 Godox V860IIN（V860II 尼康版）V1.9 针对 Nikon Z6III 热靴同步问题的固件补丁。V23 已在实机上确认：测试快门档位均为全画面命中，明确包含 `1/1000 s`，H/FP 输出正常。

本项目不隶属于 Godox 或 Nikon。固件刷写存在设备损坏风险，只能用于型号完全一致的 `V860IIN`，不能刷入 V860IIC、V860IIS、V860IIF、V860IIO、V860IIIN 或其他型号。

## 文件

| 文件 | 用途 | SHA-256 |
| --- | --- | --- |
| `V860IIN V1.9.fri` | 神牛原厂恢复固件 | `3E96019C8292AD4BE09D8532572899F617DC2EED2625F742B34B6D9D4077F643` |
| `V860IIN_V1.9_z6iii_second_edge_v23.fri` | 已验证的 V23 刷写固件 | `5CAD42EB8EA7A45D18BB6B98BFC8ED0F77B741F2DE2280D9B4C528C9688FDAF9` |
| `build_v860iin_z6iii_second_edge_v23.py` | 独立、可复现的构建与校验脚本 | - |
| `CHANGELOG.md` | V1-V23 的实验过程和失败原因 | - |

## 原厂缺陷

原厂 V1.9 的 PC1 输入由 `PORTC INT0` 处理：

```text
PC1 下降沿
  -> ISR 0xC786
  -> Nikon 已连接分支 0xC7D2
  -> Nikon 处理器 0x91F2
  -> M / i-TTL 分派
  -> 普通闪光或 HSS 灯管波形
```

PC1 的硬件配置是 `PIN1CTRL=0x1A`，即下降沿触发。旧单反与 Z6III 在 D3/D4 命令末尾的事件顺序不同：Z6III 在 ACK 释放后仍有一个较早的 PC1 下降沿，真正应当触发本次曝光的是后续第二个下降沿。

原厂程序把每个满足条件的 PC1 下降沿直接送入 `0x91F2`。因此它会在第一个 ACK 后边沿过早处理闪光，随后真正曝光边沿到来时，类型或一次性状态已经被消费，照片无法捕获闪光。这个问题不是固定的灯管点火延迟，按 `20/24/50/69 ms` 调整无法同时覆盖普通同步、i-TTL 和不同快门速度。

## 核心思路

V23 不增加固定延迟，也不重写原厂普通闪光或 HSS 波形。它用原厂未使用的 `GPIORF` bit 1:0 保存一次曝光的边沿阶段：

```text
状态 00  空闲
     |
     | 收到有效 D3/D4，并轻量提交当前类型
     v
状态 10  ACK 尚未释放
     |
     | ACK 释放
     v
状态 11  等待 ACK 后第一个下降沿
     |
     | 第一个下降沿：只推进状态，不闪光
     v
状态 01  等待第二个下降沿
     |
     | 第二个下降沿：清状态并尾调用原厂 0x91F2
     v
状态 00
```

轻量提交只复制即时分派所需的当前帧类型和必要功率数据。D3 的 M/Multi 模式继续保留闪光灯面板设置的手动功率，不被相机帧覆盖。ACK 宽度、完整 D3/D4 解析器、连接检测、M/i-TTL 分派、普通闪光和 HSS 波形全部保留原厂实现。

## 重点代码

V23 在原厂末尾空洞 `0x13B4C-0x13BBB` 中加入 112 字节状态机。第二边沿门控的关键 AVR 指令为：

```asm
; GPIORF bit 0 = READY, bit 1 = VALID/edge ordinal
pc1_wrapper:
    sbis 0x0f, 0            ; ACK released?
    ret                     ; no: ignore pre-ACK edge
    sbis 0x0f, 1            ; first post-ACK edge already consumed?
    rjmp pc1_second

pc1_first:
    cbi  0x0f, 1            ; 11 -> 01
    ret                     ; advance protocol phase only

pc1_second:
    cbi  0x0f, 0            ; 01 -> 00
    jmp  0x91f2             ; unchanged factory Nikon handler
```

四个现场跳转：

| 地址 | 原厂行为 | V23 行为 |
| --- | --- | --- |
| `0xFEE4` | 发布新命令 | 发布命令并清空上一代边沿状态 |
| `0xC7D2` | 每个 PC1 直接调用 `0x91F2` | 进入第二边沿门控 |
| `0x10398` | 准备 ACK 输出端口 | 轻量提交当前 D3/D4 类型后准备 ACK |
| `0x103AC` | 释放 ACK | 原子释放 ACK 并武装两边沿状态 |

相对原厂解码 BIN 共改变 122 个字节，所有变化必须落在上述四个 4 字节现场和 `0x13B4C-0x13BBB` 代码洞中。

## 构建固件

这里没有神牛原始 C 源码可供传统编译。所谓“构建”是：严格校验原厂 V1.9，写入已审计的 AVR 机器码补丁，再重新生成 Godox G1 使用的 FRI 容器。

依赖：

- Python 3.10 或更高版本，仅使用标准库。
- `avr-objdump`，用于 ATxmega128A1U 控制流复核。

Windows 可通过 MSYS2 安装 AVR Binutils：

```powershell
C:\msys64\usr\bin\pacman.exe -S --needed mingw-w64-x86_64-avr-binutils
$env:PATH = "C:\msys64\mingw64\bin;$env:PATH"
avr-objdump --version
```

Debian/Ubuntu：

```bash
sudo apt install python3 binutils-avr
avr-objdump --version
```

在仓库根目录构建并同时检查已发布 V23：

```powershell
python .\build_v860iin_z6iii_second_edge_v23.py --check-release
```

Linux/macOS shell：

```bash
python3 ./build_v860iin_z6iii_second_edge_v23.py --check-release
```

生成文件位于 `build/`：

```text
V860IIN_V1.9_z6iii_second_edge_v23.bin
V860IIN_V1.9_z6iii_second_edge_v23.fri
V860IIN_V1.9_z6iii_second_edge_v23.dis
V860IIN_V1.9_z6iii_second_edge_v23_report.txt
```

## 自动检查

构建器在输出固件前必须全部通过：

1. 原厂 FRI SHA-256、解码 BIN SHA-256 和镜像长度校验。
2. FRI 头部 MD5、Intel HEX 每行校验和及 EOF 校验。
3. 每个原厂补丁现场的预期字节校验。
4. 122 个改动字节的地址白名单校验。
5. GPIORF 引用位置和读写类型校验。
6. 生成 BIN 与已验证 V23 BIN SHA-256 校验。
7. 生成 FRI 与已验证 V23 FRI SHA-256 校验。
8. FRI 解包、重新封包和镜像回环校验。
9. `avr-objdump` 对四个跳转、状态转换、原厂 `0x91F2`、HSS 定时器和 ACK 解析路径的控制流校验。
10. 使用 `--check-release` 时，重新生成的 FRI 与仓库发布文件逐字节比较。

若只想检查容器和哈希、机器上暂时没有 AVR Binutils，可以使用：

```powershell
python .\build_v860iin_z6iii_second_edge_v23.py --check-release --skip-disassembly
```

这会降低检查覆盖度，不应作为正式发布校验。

## 手工检查

核对发布文件哈希：

```powershell
Get-FileHash -Algorithm SHA256 '.\V860IIN V1.9.fri'
Get-FileHash -Algorithm SHA256 '.\V860IIN_V1.9_z6iii_second_edge_v23.fri'
```

查看完整生成报告：

```powershell
Get-Content '.\build\V860IIN_V1.9_z6iii_second_edge_v23_report.txt'
```

只反汇编状态机区域：

```powershell
avr-objdump -D -b binary -m avr:102 `
  --start-address=0x13B4C --stop-address=0x13BBC `
  '.\build\V860IIN_V1.9_z6iii_second_edge_v23.bin'
```

预期可以看到 `0x13B54/0x13B58` 的两次 `sbis`、`0x13B5C/0x13B60` 的两次 `cbi`，以及 `0x13B62 -> 0x91F2` 的尾跳转。

## 刷写与恢复

1. 闪光灯必须脱离相机，通过 Godox G1 刷入 V23。
2. 单独开机检查 LCD、按键、TEST 和回电；自行闪光时立即关机并恢复原厂。
3. 首次装机使用低功率、单张测试，确认没有开机误闪或连续闪光。
4. 出现异常发热、重启、连续误闪或 G1 错误时立即停止。
5. 恢复时同样脱离相机，刷入 `V860IIN V1.9.fri`。

## 参考资料

- [Microchip ATxmega128A1U 产品页与数据手册](https://www.microchip.com/en-us/product/ATxmega128A1U)
- [GNU Binutils / objdump 文档](https://sourceware.org/binutils/docs/binutils/objdump.html)
- [Nikon Z6III 在线参考指南](https://onlinemanual.nikonimglib.com/z6III/en/)
- [Godox 固件下载页](https://www.godox.com/firmware-flash/)
- Godox V860IIIN V1.1 官方固件，仅用于交叉验证新一代 Nikon 路径的边沿处理和 HSS 波形，未复制到本仓库。
- 240 fps 实机录像用于区分 V22 的闪光、机械声和屏幕黑场；录像不属于构建输入，也不保存在发布仓库。
- 完整逆向过程、失败版本和判断修正见 [`CHANGELOG.md`](CHANGELOG.md)。

## 许可证

本项目编写的 Python 脚本和文档采用 [MIT License](LICENSE)。仓库中的 Godox `.fri` 文件是为互操作、修复和恢复保留的厂商固件及其补丁版本，不因此转为 MIT 授权；相关商标和原始固件权利归各自权利人所有。
