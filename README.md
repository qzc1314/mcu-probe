# MCU Probe —— 单片机运行时探针

**是什么**：一个命令行小工具。不开 Keil 界面、不装驱动、不用另买调试器，直接问板子三件事——你现在跑到哪了（崩没崩）、这个变量现在多少、把内存整块抓下来。

**给谁用**：玩 STM32 的 DIY 爱好者（不需要懂 SWD、不需要懂寄存器）；以及替他动手的 agent（加 `--json` 就行）。

## 三分钟开始

前提四样：

- **Windows**（依赖 ST-LINK Utility 的命令行工具）
- **Keil** 能编译（本工具读它生成的 `.map` 和 `.axf`）
- **ST-LINK Utility** 已安装（本工具用它自带的 `ST-LINK_CLI.exe`）
- 板子接着

两个外部程序装在默认位置会自动找到。装在别处的话，任选一种方式告诉它：

1. 命令行 `--cli 路径` / `--uv4 路径`
2. 环境变量 `STLINK_CLI` / `UV4`
3. 写一个 `probe.local.json`，放在**当前目录**或 **`~/.dsh/`** 下：

```json
{
  "cli": "D:\\tools\\stlink\\ST-LINK Utility\\ST-LINK_CLI.exe",
  "uv4": "D:\\Keil_v5\\UV4\\UV4.exe"
}
```

> 真装成插件（在 `node_modules` 里）以后，别改包内的文件——升级会丢。用 `~/.dsh/probe.local.json`。


然后：

```bat
python probe.py where -p D:\my-project
```

真实输出（STM32F103 + FreeRTOS，程序正常运行中）：

```
=== 现在在哪 ===
  结论   : 在跑，但 CPU 在空闲任务里转 —— 没活干，等中断
  位置   : prvIdleTask + 0x3E   [tasks.c:3432]
  PC     : 0x0800127E
  主栈   : 0x20001FF0
  任务栈 : 0x20000950
  返回   : 0x08001685
```

程序崩了的时候：

```
=== 现在在哪 ===
  结论   : 崩了：卡在 HardFault 死循环里
  位置   : 中断 #3 HardFault（HardFault_Handler）
  PC     : 0x08000EFE
```

这两段都是实测输出，不是示例编的。

## 实战：一句「程序不响应了」查到底

故意写了个会崩的固件（`_demo/freertos_bug.c`）：一个任务循环跑到第 10 轮时，调用了一个没初始化的回调指针。

```
> python probe.py where -p D:\my-project
  结论   : 崩了：卡在 HardFault 死循环里
  位置   : 中断 #3 HardFault（HardFault_Handler）

> python probe.py why -p D:\my-project
=== 为什么崩 ===
  崩在哪   : 0x60000000（不在 Flash 代码区）
  谁跳过去 : StartDefaultTask + 0x20   [freertos.c:127]   (LR = 0x08000D81)
  原因     : 跳进了一段不是代码的地方
  出错栈   : 任务栈 @ 0x20000F88
  硬件记录 : CFSR=0x00020000  HFSR=0x40000000
```

顺着 `StartDefaultTask + 0x20` 回源码一看，就是那句没初始化的回调调用（`freertos.c` 第 127 行）。

源码行号是直接从 `.axf` 里的 DWARF 行表解出来的，不依赖 Keil 的调试界面；工程没开调试信息时自动退回「函数名 + 偏移」。

`why` 做的是：读硬件故障寄存器（CFSR/BFAR）+ 从栈里把「出事那一刻的现场」刨出来。
Cortex-M 在进异常时会把 R0-R3/R12/LR/PC/xPSR 压栈，所以哪怕程序已经死在死循环里，
出事时的 PC 和 LR 还在栈上——这就是不用断点也能还原现场的原因。

## 不只是「不用开 Keil」

省一步不是价值。真正不一样的是：Keil 的调试是**给人点的**，这个工具是**给人调的**。

| 它做的事 | Keil 里要怎么做 |
|---|---|
| `check`：烧完一条命令判死活（PASS/FAIL + 在哪 + 堆/占用） | 烧完自己盯着看现象，或者手动 halt 看在哪 |
| `profile`：采样几秒，回答「CPU 时间花在哪个函数」 | 有性能分析器，但要配置、要人看结果 |
| `why`：崩了直接给故障地址、从哪个函数跳过去、**哪一行**、硬件原因 | 停在 HardFault_Handler，自己从栈里刨 R14/PC，再对着汇编找行 |
| `reset_reason` / `pin` / `clock`：复位原因、引脚状态、实际主频，都是人话 | 开寄存器窗口，对着参考手册一位一位解 |
| `build`：编译并把错误变成「文件:行 编号 内容」 | 错误混在几百行日志里 |
| `snap` + `diff`：两次内存快照对比，指出哪个变量变了 | 没有这个动作，只能一个个变量盯着看 |

因为它们都是**命令**，所以能串起来：烧录 → 等 → 判定 → 崩了查现场 → 抓快照 → 再烧。
人不用一直守着，agent 也能跑这个循环。

## 全部命令

| 想干的事 | 命令 |
|---|---|
| 看看认到了什么工程、什么板子 | `python probe.py info -p 工程目录` |
| 它现在跑到哪了 | `python probe.py where -p 工程目录` |
| **烧完到底成没成（一句话）** | `python probe.py check --flash -p 工程目录` |
| **CPU 时间花在哪个函数** | `python probe.py profile --seconds 10 -p 工程目录` |
| **守着板子，一崩就记下来** | `python probe.py monitor --minutes 30 -p 工程目录` |
| **上次为什么重启** | `python probe.py reset_reason -p 工程目录` |
| **这个引脚现在什么状态** | `python probe.py pin PA12 -p 工程目录` |
| **实际主频多少** | `python probe.py clock -p 工程目录` |
| **编译，并把错误列出来** | `python probe.py build -p 工程目录` |
| **选项字节 / 读保护** | `python probe.py ob -p 工程目录` |
| 崩了的话，查为什么崩 | `python probe.py why -p 工程目录` |
| Flash / RAM 用了多少 | `python probe.py size -p 工程目录` |
| FreeRTOS 堆还剩多少、碎不碎 | `python probe.py heap -p 工程目录` |
| 看一个变量 | `python probe.py peek ucHeap --count 4 -p 工程目录` |
| 看一个浮点 | `python probe.py peek g_temp --type f32 -p 工程目录` |
| 看一个字符串 | `python probe.py str g_name -p 工程目录` |
| 看任意地址 | `python probe.py mem 0x20000000 --count 8 -p 工程目录` |
| 搜符号（不知道变量叫啥时） | `python probe.py sym Handler -p 工程目录` |
| 抓内存存文件 | `python probe.py snap --size 4096 -p 工程目录` |
| 对比两次快照，看谁变了 | `python probe.py diff a.bin b.bin -p 工程目录` |
| 盯着变量看变不变 | `python probe.py watch g_flag --times 6 --interval 500 -p 工程目录` |
| 量一下供电压 | `python probe.py volt -p 工程目录` |
| 看全部寄存器 | `python probe.py regs -p 工程目录` |
| 复位 | `python probe.py reset -p 工程目录` |
| 烧录（不用开 Keil） | `python probe.py flash -p 工程目录` |
| 整片擦除（烧不进去时救急） | `python probe.py erase --yes -p 工程目录` |

`-p` 可以省略：在工程目录里（或它的子目录里）直接跑，会自己往上找。

常用参数：`--json` 输出结构化结果；`--save 文件` 同时存一份；`--sn` 多块板子时指定序列号。

## 它是怎么做到的

- 用 ST-LINK Utility 自带的 `ST-LINK_CLI.exe`，走 SWD，**热连接**（不复位，不打断正在跑的程序）
- 用 Keil 编译生成的 `.map`，把 `0x080014B2` 这种地址翻译成 `prvIdleTask + 0x3E`
- 一次命令大约 0.2～0.5 秒

**踩过的坑（都留在代码注释里了）**

- `ST-LINK_CLI` 的 `-r8` / `-r32` 第二个参数是**十六进制字节数**，不是它 help 里写的"字数"
- `-Run` 在芯片本来就跑着的时候会**把芯片复位**，现场全清空。所以本工具从不调 `-Run`
- `-Dump` 的 size 参数反而是十进制

## 做不到什么（别指望）

- **断点**：设了之后芯片不会停下，而是直接进 HardFault。实测三次一致（断点在不执行的地址上没事，执行到了就崩）。所以**不支持断点**。
- **单步 / 调用栈 / 实时变量窗口**：不支持。
- **串口打印**：没有。用 `snap` 抓内存代替。
- **回到过去**：只能看"现在"，看不到"刚才发生了什么"。

## 为什么这点能耐也够用

大多数「程序不响应了 / 卡住了 / 没输出」，本质是**崩了**或者**卡在某个循环里**——`where` 一次就能看出来，不用断点。

真碰上抓不住的问题（毫秒级竞态、跑很久才错一次），再上 GDB 调试器也不迟。

## 文件

- `probe.py` —— 本体，纯 Python 标准库，无第三方依赖
- `plugin/` —— 一个薄插件：只负责把工具调用转发给 `probe.py`
- `_t/` —— 实测留下的输出样本
- `_demo/` —— 故意写崩的固件，用来复现「程序不响应」的排查过程

## 装成 DSH 插件

装完之后 agent 可以直接调 `mcu_probe` 工具，不用记命令。

**直接从 GitHub 装**（不用发 npm，实测可用）：

```bash
dsh plugin add "github:qzc1314/mcu-probe#main&path:/plugin"
```

`&path:/plugin` 别漏——插件在仓库的 `plugin/` 子目录里，不是仓库根。

**本地开发**时也可以让 DSH 直接指向目录：

```
plugin_manager install_bundle  target = <本仓库目录>\plugin
```

装完重启 DSH，插件才加载。

插件里只有转发逻辑（拼参数、起 `python probe.py`、把 JSON 变成一句话摘要），
真正的活全在 `probe.py`。所以 DSH 升级最多影响那个转发文件，工具本体不受影响。

