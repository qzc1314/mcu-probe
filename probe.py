#!/usr/bin/env python3
# -*- coding: utf-8 -*-
r"""probe.py —— 单片机运行时探针 v0.1

不开 Keil 界面、不装驱动，直接问板子三件事：

    where      它现在跑到哪了（崩没崩）
    peek       某个变量现在是多少
    snap       把内存整块抓下来存成文件

只要给一个 Keil 工程目录，.map 和 ST-LINK_CLI 自己找。

用法：
    python probe.py where                 （在工程目录里跑）
    python probe.py where -p D:\my-project
    python probe.py info  -p D:\my-project
    python probe.py peek  ucHeap --count 8 -p D:\my-project
    python probe.py snap  --size 4096 -p D:\my-project
    python probe.py sym   Handler -p D:\my-project

给 agent 用：任何命令加 --json，输出结构化结果。
"""

from __future__ import annotations

import argparse
import contextlib
import io
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import time
from collections import Counter
from pathlib import Path

VERSION = "0.1.0"

EXC_NAMES = {
    1: "Reset", 2: "NMI", 3: "HardFault", 4: "MemManage", 5: "BusFault",
    6: "UsageFault", 11: "SVCall", 12: "DebugMonitor", 14: "PendSV", 15: "SysTick",
}

SYM_RE = re.compile(
    r"^\s{4}(\S+)\s+0x([0-9A-Fa-f]{8})\s+(Thumb Code|Code|Data|Zero Init|Number)\s+(\d+)\s+(\S+)\s*$"
)
REGION_RE = re.compile(
    r"Execution Region (\S+) \(Exec base: 0x([0-9A-Fa-f]{8}), Load base: 0x[0-9A-Fa-f]{8}, "
    r"Size: 0x([0-9A-Fa-f]{8}), Max: 0x([0-9A-Fa-f]{8})"
)

CLI_CANDIDATES = [
    r"%ProgramFiles%\STMicroelectronics\STM32 ST-LINK Utility\ST-LINK Utility\ST-LINK_CLI.exe",
    r"%ProgramFiles(x86)%\STMicroelectronics\STM32 ST-LINK Utility\ST-LINK Utility\ST-LINK_CLI.exe",
    r"%LOCALAPPDATA%\Programs\STMicroelectronics\STM32 ST-LINK Utility\ST-LINK Utility\ST-LINK_CLI.exe",
]


class ProbeError(Exception):
    pass


def load_local_config() -> dict:
    """本机私有配置 probe.local.json，不进仓库。

    按顺序找：脚本所在目录 → 当前目录 → 用户目录（~/.dsh/probe.local.json）。
    真做成插件装进 node_modules 以后，改脚本目录里的文件不靠谱（升级会丢），
    所以用户目录那一份才是长期可用的位置。

    内容例如：
        { "cli": "D:\\tools\\stlink\\ST-LINK Utility\\ST-LINK_CLI.exe",
          "uv4": "D:\\Keil_v5\\UV4\\UV4.exe" }
    """
    for base in (Path(__file__).resolve().parent, Path.cwd(), Path.home() / ".dsh"):
        candidate = base / "probe.local.json"
        if candidate.is_file():
            try:
                return json.loads(candidate.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
    return {}


# --------------------------------------------------------------------------
# 找文件
# --------------------------------------------------------------------------

def find_cli(explicit: str | None) -> Path:
    if explicit:
        p = Path(explicit)
        if p.is_file():
            return p
        raise ProbeError(f"指定的 ST-LINK_CLI 不存在：{p}")
    from_env = os.environ.get("STLINK_CLI")
    if from_env and Path(from_env).is_file():
        return Path(from_env)
    from_local = load_local_config().get("cli")
    if from_local and Path(from_local).is_file():
        return Path(from_local)
    for candidate in CLI_CANDIDATES:
        expanded = os.path.expandvars(candidate)
        if Path(expanded).is_file():
            return Path(expanded)
    found = shutil.which("ST-LINK_CLI.exe") or shutil.which("ST-LINK_CLI")
    if found:
        return Path(found)
    raise ProbeError(
        "找不到 ST-LINK_CLI.exe。装 ST-LINK Utility，然后用下面任意一种方式告诉我在哪：\n"
        "  1) 命令行加 --cli 路径\n"
        "  2) 设环境变量 STLINK_CLI\n"
        "  3) 在本目录放 probe.local.json：{\"cli\": \"D:\\\\tools\\\\...\\\\ST-LINK_CLI.exe\"}"
    )


def find_map(start: str, explicit: str | None) -> Path:
    if explicit:
        p = Path(explicit)
        if p.is_file():
            return p
        raise ProbeError(f"指定的 .map 不存在：{p}")

    p = Path(start).resolve()
    if p.is_file():
        if p.suffix.lower() == ".map":
            return p
        sibling = p.parent / (p.stem + ".map")
        if sibling.is_file():
            return sibling
        p = p.parent
    if not p.is_dir():
        raise ProbeError(f"目录不存在：{p}")

    maps = [m for m in p.rglob("*.map") if m.is_file()]
    if not maps:
        raise ProbeError(f"{p} 底下没有 .map。先在 Keil 里编译一次，或者用 --map 指定。")
    maps.sort(key=lambda m: m.stat().st_mtime, reverse=True)
    return maps[0]


# --------------------------------------------------------------------------
# 读 .map
# --------------------------------------------------------------------------

class ImageMap:
    def __init__(self, path: Path):
        self.path = path
        self.symbols: dict[str, dict] = {}
        self.regions: dict[str, dict] = {}
        text = path.read_text(encoding="utf-8", errors="replace")
        for line in text.splitlines():
            m = SYM_RE.match(line)
            if m:
                name, addr, kind, size, obj = m.groups()
                self.symbols[name] = {
                    "name": name,
                    "addr": int(addr, 16),
                    "size": int(size),
                    "kind": kind,
                    "obj": obj,
                }
            r = REGION_RE.search(line)
            if r:
                self.regions[r.group(1)] = {
                    "base": int(r.group(2), 16),
                    "size": int(r.group(3), 16),
                    "max": int(r.group(4), 16),
                }
        self.axf = find_axf(path)
        self._lines_loaded = False
        self._lines: LineTable | None = None

    @property
    def lines(self) -> "LineTable | None":
        if not self._lines_loaded:
            self._lines_loaded = True
            if self.axf:
                table = LineTable(self.axf)
                self._lines = table if table.rows else None
        return self._lines

    @property
    def ram(self) -> tuple[int, int]:
        for name, region in self.regions.items():
            if "IRAM" in name.upper() or "RAM" in name.upper():
                return region["base"], region["max"] or region["size"]
        return 0x20000000, 20 * 1024

    def find(self, query: str) -> dict:
        """先精确匹配，再唯一包含匹配。"""
        if query in self.symbols:
            return self.symbols[query]
        hits = [s for n, s in self.symbols.items() if query.lower() in n.lower()]
        if not hits:
            raise ProbeError(f".map 里没有叫 {query} 的符号。用 `sym {query}` 搜搜看。")
        if len(hits) > 1:
            names = ", ".join(sorted(s["name"] for s in hits)[:8])
            raise ProbeError(f"{query} 匹配到 {len(hits)} 个符号：{names}。写全一点。")
        return hits[0]

    def search(self, query: str) -> list[dict]:
        q = query.lower()
        return sorted(
            (s for n, s in self.symbols.items() if q in n.lower()),
            key=lambda s: s["addr"],
        )

    def at(self, addr: int) -> dict | None:
        """地址落在哪个函数里。size 为 0 的符号只用来兜底。"""
        even = addr & ~1
        best = None
        for sym in self.symbols.values():
            start = sym["addr"] & ~1
            if start > even:
                continue
            end = start + max(sym["size"], 1)
            inside = even < end if sym["size"] else even == start
            if inside and (best is None or start > (best["addr"] & ~1)):
                best = sym
        return best


# --------------------------------------------------------------------------
# 源码行号：直接读 .axf 里的 DWARF 行表
# --------------------------------------------------------------------------

def find_axf(map_path: Path) -> Path | None:
    same = map_path.with_suffix(".axf")
    if same.is_file():
        return same
    found = sorted(map_path.parent.rglob("*.axf"),
                   key=lambda p: p.stat().st_mtime, reverse=True)
    return found[0] if found else None


class LineTable:
    """地址 → (文件, 行号)。只认 DWARF 2/3/4 的行表，认不出来就当没有。"""

    def __init__(self, path: Path):
        self.path = path
        self.rows: list[tuple[int, str, int, int]] = []
        self.seq_end: dict[int, int] = {}
        try:
            self._load()
        except Exception:
            self.rows = []
            self.seq_end = {}

    def _load(self) -> None:
        blob, base = _read_section(self.path.read_bytes(), ".debug_line")
        rows: list[tuple[int, str, int, int]] = []
        seq_end: dict[int, int] = {}
        seq = 0
        pos = 0
        while pos < len(blob):
            length = struct.unpack_from("<I", blob, pos)[0]
            if length == 0:
                break
            unit_end = pos + 4 + length
            pos += 4
            version = struct.unpack_from("<H", blob, pos)[0]
            pos += 2
            header_len = struct.unpack_from("<I", blob, pos)[0]
            pos += 4
            header_end = pos + header_len

            min_inst = blob[pos]
            pos += 1
            if version >= 4:
                pos += 1
            pos += 1                                    # default_is_stmt
            line_base = struct.unpack_from("<b", blob, pos)[0]
            pos += 1
            line_range = blob[pos]
            pos += 1
            opcode_base = blob[pos]
            pos += 1
            std = list(blob[pos:pos + opcode_base - 1])
            pos += opcode_base - 1

            while blob[pos] != 0:                       # include_directories
                pos = blob.index(b"\x00", pos) + 1
            pos += 1

            files: list[str] = []
            while True:                                 # file_names
                end = blob.index(b"\x00", pos)
                if end == pos:
                    pos += 1
                    break
                files.append(blob[pos:end].decode(errors="replace"))
                pos = end + 1
                _, pos = _uleb(blob, pos)
                _, pos = _uleb(blob, pos)
                _, pos = _uleb(blob, pos)

            pos = header_end
            address, file_index, line = 0, 1, 1
            while pos < unit_end:
                op = blob[pos]
                pos += 1
                if op >= opcode_base:
                    adjust = op - opcode_base
                    address += (adjust // line_range) * min_inst
                    line += line_base + (adjust % line_range)
                    if 0 < file_index <= len(files):
                        rows.append((address, files[file_index - 1], line, seq))
                elif op == 0:
                    size, pos = _uleb(blob, pos)
                    sub = blob[pos]
                    pos += 1
                    if sub == 1:                        # end_sequence
                        seq_end[seq] = address
                        seq += 1
                        address, file_index, line = 0, 1, 1
                    elif sub == 2:                      # set_address
                        address = struct.unpack_from("<I", blob, pos)[0]
                    pos += size - 1
                elif op == 1:                           # copy
                    if 0 < file_index <= len(files):
                        rows.append((address, files[file_index - 1], line, seq))
                elif op == 2:
                    advance, pos = _uleb(blob, pos)
                    address += advance * min_inst
                elif op == 3:
                    step, pos = _sleb(blob, pos)
                    line += step
                elif op == 4:
                    file_index, pos = _uleb(blob, pos)
                elif op == 8:
                    address += ((255 - opcode_base) // line_range) * min_inst
                elif op == 9:
                    address += struct.unpack_from("<H", blob, pos)[0]
                    pos += 2
                else:
                    for _ in range(std[op - 1] if op - 1 < len(std) else 0):
                        _, pos = _uleb(blob, pos)
            pos = unit_end

        rows.sort()
        self.rows = rows
        self.seq_end = seq_end

    def lookup(self, address: int) -> tuple[int, str, int, int] | None:
        lo, hi, best = 0, len(self.rows) - 1, None
        while lo <= hi:
            mid = (lo + hi) // 2
            if self.rows[mid][0] <= address:
                best = self.rows[mid]
                lo = mid + 1
            else:
                hi = mid - 1
        if best is None:
            return None
        # 地址落在这一段的末尾之外（比如跳到不存在的 0x60000000），不算命中
        end = self.seq_end.get(best[3])
        if end is not None and address >= end:
            return None
        return best


def _uleb(buf: bytes, pos: int) -> tuple[int, int]:
    value = shift = 0
    while True:
        byte = buf[pos]
        pos += 1
        value |= (byte & 0x7F) << shift
        shift += 7
        if not byte & 0x80:
            return value, pos


def _sleb(buf: bytes, pos: int) -> tuple[int, int]:
    value = shift = 0
    while True:
        byte = buf[pos]
        pos += 1
        value |= (byte & 0x7F) << shift
        shift += 7
        if not byte & 0x80:
            if byte & 0x40:
                value -= 1 << shift
            return value, pos


def _read_section(data: bytes, wanted: str) -> tuple[bytes, int]:
    """从 ELF 里取一个段的内容。"""
    if data[:4] != b"\x7fELF":
        raise ValueError("not an ELF file")
    shoff = struct.unpack_from("<I", data, 0x20)[0]
    shentsize = struct.unpack_from("<H", data, 0x2E)[0]
    shnum = struct.unpack_from("<H", data, 0x30)[0]
    shstrndx = struct.unpack_from("<H", data, 0x32)[0]

    def header(index: int) -> tuple[int, int]:
        off = shoff + index * shentsize
        name, _t, _f, _a, soff, size = struct.unpack_from("<IIIIII", data, off)
        return name, soff, size

    _n, str_off, _s = header(shstrndx)
    for index in range(shnum):
        name, soff, size = header(index)
        start = str_off + name
        end = data.index(b"\x00", start)
        if data[start:end].decode(errors="replace") == wanted:
            return data[soff:soff + size], soff
    raise ValueError(f"section {wanted} not found")


def line_hint(image: "ImageMap", address: int) -> str | None:
    table = image.lines
    if not table:
        return None
    hit = table.lookup(address & ~1)
    if not hit:
        return None
    name, line = hit[1].replace("\\", "/").split("/")[-1], hit[2]
    return f"{name}:{line}"


# --------------------------------------------------------------------------
# 跟板子说话
# --------------------------------------------------------------------------

class Probe:
    def __init__(self, cli: Path, sn: str | None = None):
        self.cli = str(cli)
        self.conn = ["-c", f"SN={sn}", "SWD", "HOTPLUG"] if sn else ["-c", "SWD", "HOTPLUG"]
        self._family: str | None = None

    def _run(self, args: list[str], timeout: int = 25) -> str:
        cmd = [self.cli] + self.conn + args
        try:
            done = subprocess.run(
                cmd, capture_output=True, text=True,
                encoding="utf-8", errors="replace", timeout=timeout,
            )
        except subprocess.TimeoutExpired:
            raise ProbeError("ST-LINK_CLI 超时：板子没接？还是被 Keil 占着调试口？")
        except OSError as exc:
            raise ProbeError(f"跑不起 ST-LINK_CLI：{exc}")
        return (done.stdout or "") + (done.stderr or "")

    @staticmethod
    def _body(text: str) -> str:
        lines = text.splitlines()
        for index, line in enumerate(lines):
            if line.startswith("Device family"):
                return "\n".join(lines[index + 1:]).strip()
        return text.strip()

    def probes(self) -> str:
        return self._run(["-List"])

    def family(self) -> str:
        if self._family is None:
            out = self._run(["-TVolt"])
            match = re.search(r"Device family: (.+)", out)
            self._family = match.group(1).strip() if match else "未知芯片"
        return self._family

    def regs(self) -> dict:
        out = self._body(self._run(["-CoreReg"]))
        regs = {
            m.group(1): int(m.group(2), 16)
            for m in re.finditer(
                r"^\s*(R\d+|APSR|IPSR|EPSR|MSP|PSP|XPSR|PC)\s+=\s+0x([0-9A-Fa-f]+)", out, re.M
            )
        }
        if "PC" not in regs:
            raise ProbeError("读不到寄存器。板子没上电 / 没接 SWD / 芯片被读保护了？")
        return regs

    def run_app(self) -> None:
        """故意什么都不做。

        实测：ST-LINK_CLI 的 -Run 在芯片本来就跑着的时候会把芯片复位，
        现场全清空（tick 从 12257 掉回 1249）。而 -CoreReg 自己会 halt/读完/放回去，
        所以根本不需要调 -Run。这个函数留着只是为了不让调用点散落。
        """
        return

    def read_bytes(self, addr: int, count: int) -> bytes:
        # ST-LINK_CLI 的 -r8 第二个参数是十六进制表示的「字节数」
        out = self._body(self._run(["-r8", hex(addr), hex(count)]))
        data = bytearray()
        for m in re.finditer(r"0x[0-9A-Fa-f]{8}\s*:(.*)", out):
            data += bytes(int(t, 16) for t in re.findall(r"\b[0-9A-Fa-f]{2}\b", m.group(1)))
        if not data:
            # 退路：按字读，再拆
            words = self.read_words(addr & ~3, (count + 3) // 4 + 1)
            raw = b"".join(w.to_bytes(4, "little") for w in words)
            data = bytearray(raw[(addr & 3):(addr & 3) + count])
        return bytes(data[:count])

    def read_words(self, addr: int, count: int) -> list[int]:
        # 注意：ST-LINK_CLI 的 -r32 第二个参数其实是「字节数」，而且是十六进制（跟它自己的 help 不一致）
        out = self._body(self._run(["-r32", hex(addr), hex(count * 4)]))
        words: list[int] = []
        for m in re.finditer(r"0x[0-9A-Fa-f]{8}\s*:(.*)", out):
            words += [int(t, 16) for t in re.findall(r"\b[0-9A-Fa-f]{8}\b", m.group(1))]
        if not words:
            raise ProbeError("读内存失败（地址不对？芯片被读保护？）")
        return words

    def dump(self, addr: int, size: int, dest: Path) -> None:
        dest.parent.mkdir(parents=True, exist_ok=True)
        out = self._run(["-Dump", hex(addr), str(size), str(dest)], timeout=60)
        if not dest.is_file():
            raise ProbeError(f"抓内存失败：{self._body(out)[-200:]}")

    def _run_plain(self, args: list[str], timeout: int = 180) -> str:
        cmd = [self.cli] + list(args)
        try:
            done = subprocess.run(cmd, capture_output=True, text=True,
                                  encoding="utf-8", errors="replace", timeout=timeout)
        except subprocess.TimeoutExpired:
            raise ProbeError("ST-LINK_CLI 超时")
        return (done.stdout or "") + (done.stderr or "")

    def program(self, hex_path: Path) -> None:
        out = self._run_plain(["-c", "SWD", "-P", str(hex_path), "-V", "-Rst"])
        if "Programming Complete" not in out:
            raise ProbeError(f"烧录失败：{self._body(out)[-200:]}")

    def erase(self) -> None:
        out = self._run_plain(["-c", "SWD", "-ME"])
        if "rror" in out:
            raise ProbeError(f"擦除失败：{self._body(out)[-200:]}")


# --------------------------------------------------------------------------
# 小工具
# --------------------------------------------------------------------------

TYPE_WIDTH = {"u8": 1, "u16": 2, "u32": 4, "s32": 4, "f32": 4}


def hx(value: int) -> str:
    return f"0x{value:08X}"


def decode(raw: bytes, kind: str) -> list:
    width = TYPE_WIDTH[kind]
    values = []
    for offset in range(0, len(raw) - width + 1, width):
        chunk = raw[offset:offset + width]
        if kind == "f32":
            values.append(struct.unpack("<f", chunk)[0])
        elif kind == "s32":
            values.append(int.from_bytes(chunk, "little", signed=True))
        else:
            values.append(int.from_bytes(chunk, "little"))
    return values


def render(values, kind: str) -> list[str]:
    lines = []
    for index, value in enumerate(values):
        if kind == "f32":
            bits = struct.unpack("<I", struct.pack("<f", value))[0]
            lines.append(f"  [{index}] {value:g}   (0x{bits:08X})")
        else:
            lines.append(f"  [{index}] {value}   (0x{value & 0xFFFFFFFF:08X})")
    return lines


# --------------------------------------------------------------------------
# 命令
# --------------------------------------------------------------------------

def cmd_info(image: ImageMap, cli_path, args) -> dict:
    ram_base, ram_size = image.ram
    result = {
        "version": VERSION,
        "map": str(image.path),
        "symbols": len(image.symbols),
        "ram": {"base": hx(ram_base), "size": ram_size},
        "cli": str(cli_path) if cli_path else None,
        "probe": None,
        "voltage": None,
    }
    if cli_path:
        probe = Probe(cli_path, args.sn)
        try:
            raw = probe.probes()
            keep = [line.strip() for line in raw.splitlines()
                    if re.match(r"ST-LINK\s+(SN|FW|Firmware)", line.strip())]
            result["probe"] = keep[:4]
        except ProbeError as exc:
            result["probe"] = [f"没连上：{exc}"]
    return result


def cmd_where(image: ImageMap, cli_path, args) -> dict:
    probe = Probe(cli_path, args.sn)
    try:
        regs = probe.regs()
    finally:
        probe.run_app()

    pc = regs["PC"]
    ipsr = regs.get("IPSR", 0) & 0x1FF
    symbol = image.at(pc)
    offset = (pc & ~1) - (symbol["addr"] & ~1) if symbol else 0

    if ipsr:
        exc_name = EXC_NAMES.get(ipsr, f"IRQ{ipsr - 16}")
        handler = image.symbols.get(f"{exc_name}_Handler")
        where = f"中断 #{ipsr} {exc_name}" + (f"（{handler['name']}）" if handler else "")
    elif symbol:
        where = f"{symbol['name']} + 0x{offset:X}"
    else:
        where = "（.map 里查不到这段地址）"

    line = line_hint(image, pc)
    if line:
        where = f"{where}   [{line}]"

    verdict = "在跑"
    if ipsr:
        verdict = f"正在中断 #{ipsr} {EXC_NAMES.get(ipsr, '')}".strip()
        if ipsr == 3:
            verdict = "崩了：卡在 HardFault 死循环里"
    elif symbol and "idle" in symbol["name"].lower():
        verdict = "在跑，但 CPU 在空闲任务里转 —— 没活干，等中断"

    return {
        "pc": hx(pc),
        "where": where,
        "line": line_hint(image, pc),
        "irq": ipsr,
        "verdict": verdict,
        "msp": hx(regs.get("MSP", 0)),
        "psp": hx(regs.get("PSP", 0)),
        "lr": hx(regs.get("R14", 0)),
    }


def cmd_peek(image: ImageMap, cli_path, args) -> dict:
    symbol = image.find(args.name)
    kind = args.type
    width = TYPE_WIDTH[kind]
    count = args.count or max(1, symbol["size"] // width)
    probe = Probe(cli_path, args.sn)
    raw = probe.read_bytes(symbol["addr"], count * width)
    probe.run_app()
    return {
        "symbol": symbol["name"],
        "addr": hx(symbol["addr"]),
        "size": symbol["size"],
        "type": kind,
        "count": count,
        "values": decode(raw, kind),
        "raw": raw.hex(),
    }


CFSR_BITS = [
    (1 << 1, "读/写了一个非法地址"),
    (1 << 9, "总线上出了错（地址是真的不存在）"),
    (1 << 8, "取指令时出错（跳到不存在的地址了）"),
    (1 << 15, "BFAR 里记着出事的地址"),
    (1 << 16, "执行了未定义指令"),
    (1 << 17, "跳进了一段不是代码的地方"),
    (1 << 18, "PC 非法"),
    (1 << 12, "压栈时出错（多半是栈溢出）"),
    (1 << 11, "出栈时出错（多半是栈被踩了）"),
]

SCB = {"CFSR": 0xE000ED28, "HFSR": 0xE000ED2C, "MMFAR": 0xE000ED34, "BFAR": 0xE000ED38}


def cmd_why(image: ImageMap, cli_path, args) -> dict:
    probe = Probe(cli_path, args.sn)
    regs = probe.regs()
    ipsr = regs.get("IPSR", 0) & 0x1FF

    if not ipsr:
        probe.run_app()
        return {"crashed": False, "note": "没崩，CPU 在正常跑。用 where 看它在哪。"}

    fault = {name: probe.read_words(addr, 1)[0] for name, addr in SCB.items()}

    # EXC_RETURN 说明出事那一刻用的是哪个栈：0xFFFFFFFD = 任务栈(PSP)，其余 = 主栈(MSP)
    exc_return = regs.get("R14", 0)
    using_psp = (exc_return & 0xF) == 0xD
    sp = regs.get("PSP" if using_psp else "MSP", 0)
    words = probe.read_words(sp & ~3, 8) if 0x20000000 <= sp < 0x20020000 else [0] * 8
    probe.run_app()

    ram_base, ram_size = image.ram
    sp_in_ram = ram_base <= sp < ram_base + ram_size
    frame_empty = all(word == 0 for word in words)
    trusted = sp_in_ram and not frame_empty
    if trusted:
        trust_note = None
    elif not sp_in_ram:
        trust_note = (f"栈指针 {hx(sp)} 不在 RAM 里"
                      f"（{hx(ram_base)}~{hx(ram_base + ram_size)}），栈上那份现场是垃圾")
    else:
        trust_note = "栈帧读出来是空的，现场已经被破坏"

    def resolve(value: int) -> str | None:
        symbol = image.at(value)
        if not symbol:
            return None
        return f"{symbol['name']} + 0x{(value & ~1) - (symbol['addr'] & ~1):X}"

    return {
        "crashed": True,
        "irq": ipsr,
        "stack": "任务栈" if using_psp else "主栈",
        "sp": hx(sp),
        "frame_trusted": trusted,
        "trust_note": trust_note,
        "pc": hx(words[6]),
        "pc_symbol": resolve(words[6]) if trusted else None,
        "pc_line": line_hint(image, words[6]) if trusted else None,
        "caller": hx(words[5]),
        "caller_symbol": resolve(words[5]) if trusted else None,
        # LR 是「调用之后」的地址，往回退一条指令才是调用那一行
        "caller_line": line_hint(image, max(words[5] - 2, 0)) if trusted else None,
        "frame": {
            "r0": hx(words[0]), "r1": hx(words[1]), "r2": hx(words[2]), "r3": hx(words[3]),
            "r12": hx(words[4]), "lr": hx(words[5]), "pc": hx(words[6]), "xpsr": hx(words[7]),
        },
        "fault_registers": {k: hx(v) for k, v in fault.items()},
        "faulting_address": hx(fault["BFAR"]) if fault["CFSR"] & (1 << 15) else None,
        "reasons": [text for bit, text in CFSR_BITS if fault["CFSR"] & bit],
    }


def cmd_sym(image: ImageMap, cli_path, args) -> dict:
    hits = image.search(args.pattern)
    return {"pattern": args.pattern, "count": len(hits), "symbols": [
        {"name": s["name"], "addr": hx(s["addr"]), "size": s["size"],
         "kind": s["kind"], "obj": s["obj"]} for s in hits[: args.limit]
    ]}


def cmd_snap(image: ImageMap, cli_path, args) -> dict:
    ram_base, ram_size = image.ram
    size = args.size or ram_size
    dest = Path(args.out) if args.out else (
        image.path.parent / f"snap_{time.strftime('%Y%m%d_%H%M%S')}.bin"
    )
    probe = Probe(cli_path, args.sn)
    probe.dump(ram_base, size, dest)
    probe.run_app()
    return {
        "file": str(dest),
        "base": hx(ram_base),
        "size": size,
        "bytes": dest.stat().st_size,
    }


def cmd_watch(image: ImageMap, cli_path, args) -> dict:
    symbol = image.find(args.name)
    probe = Probe(cli_path, args.sn)
    samples = []
    last = None
    try:
        for index in range(args.times):
            raw = probe.read_bytes(symbol["addr"], 4)
            value = int.from_bytes(raw, "little")
            changed = value != last
            samples.append({"t": round(index * args.interval / 1000, 2),
                            "value": value, "changed": changed})
            last = value
            if index + 1 < args.times:
                time.sleep(args.interval / 1000)
    finally:
        probe.run_app()
    return {"symbol": symbol["name"], "addr": hx(symbol["addr"]), "samples": samples}


# --------------------------------------------------------------------------
# 更多：占用、电压、烧录、复位、堆、字符串、任意地址、寄存器、快照对比
# --------------------------------------------------------------------------

def _region(image: ImageMap, needles: tuple[str, ...]) -> dict | None:
    for name, region in image.regions.items():
        if any(needle in name.upper() for needle in needles):
            return region
    return None


def cmd_size(image: ImageMap, cli_path, args) -> dict:
    out = []
    flash = _region(image, ("IROM", "ROM"))
    if flash:
        out.append({"name": "Flash", "used": flash["size"], "total": flash["max"],
                    "percent": round(flash["size"] * 100.0 / flash["max"], 1) if flash["max"] else 0.0})
    ram = _region(image, ("IRAM", "RAM"))
    if ram:
        out.append({"name": "RAM", "used": ram["size"], "total": ram["max"],
                    "percent": round(ram["size"] * 100.0 / ram["max"], 1) if ram["max"] else 0.0})
    return {"map": str(image.path), "regions": out}


def cmd_volt(image: ImageMap, cli_path, args) -> dict:
    probe = Probe(cli_path, args.sn)
    out = probe._run(["-TVolt"])
    voltage = re.search(r"Target voltage = ([\d.]+)\s*V", out)
    device = re.search(r"Device family: (.+)", out)
    sn = re.search(r"ST-LINK SN:\s*(\w+)", out)
    fw = re.search(r"Firmware version:\s*(\w+)", out)
    return {
        "voltage": f"{voltage.group(1)} V" if voltage else None,
        "device": device.group(1).strip() if device else None,
        "sn": sn.group(1) if sn else None,
        "firmware": fw.group(1) if fw else None,
    }


def cmd_reset(image: ImageMap, cli_path, args) -> dict:
    probe = Probe(cli_path, args.sn)
    probe._run(["-Rst"])
    return {"ok": True, "note": "板子复位了，程序重新开始跑"}


def cmd_regs(image: ImageMap, cli_path, args) -> dict:
    probe = Probe(cli_path, args.sn)
    regs = probe.regs()
    probe.run_app()
    return {"registers": {name: hx(value) for name, value in regs.items()}}


def cmd_str(image: ImageMap, cli_path, args) -> dict:
    symbol = image.find(args.name)
    limit = args.max or min(symbol["size"] or 64, 256)
    probe = Probe(cli_path, args.sn)
    raw = probe.read_bytes(symbol["addr"], limit)
    probe.run_app()
    text = raw.split(b"\x00")[0].decode("utf-8", "replace")
    return {"symbol": symbol["name"], "addr": hx(symbol["addr"]), "text": text, "raw": raw.hex()}


def cmd_mem(image: ImageMap, cli_path, args) -> dict:
    addr = int(args.address, 0)
    probe = Probe(cli_path, args.sn)
    words = probe.read_words(addr, args.count)
    probe.run_app()
    return {"addr": hx(addr), "count": len(words), "words": [hx(w) for w in words]}


def _heap_usage(probe: "Probe", image: ImageMap) -> dict | None:
    """读 heap_4 的空闲链表。不是 heap_4 就返回 None。"""
    heap = image.symbols.get("ucHeap")
    start = image.symbols.get("xStart")
    endvar = image.symbols.get("pxEnd")
    if not (heap and start and endvar):
        return None
    head = probe.read_words(start["addr"], 2)
    end = probe.read_words(endvar["addr"], 1)[0]
    blocks = []
    addr = head[0]
    for _ in range(256):
        if not addr or addr == end or not (0x20000000 <= addr < 0x20010000):
            break
        nxt, size = probe.read_words(addr, 2)
        blocks.append({"addr": hx(addr), "size": size})
        addr = nxt
    free = sum(b["size"] for b in blocks)
    return {
        "heap": hx(heap["addr"]),
        "total": heap["size"],
        "free": free,
        "used": heap["size"] - free,
        "free_blocks": len(blocks),
        "largest_free": max((b["size"] for b in blocks), default=0),
        "blocks": blocks[:20],
    }


def cmd_heap(image: ImageMap, cli_path, args) -> dict:
    probe = Probe(cli_path, args.sn)
    try:
        usage = _heap_usage(probe, image)
    finally:
        probe.run_app()
    if usage is None:
        raise ProbeError("这个工程不是 heap_4（.map 里没有 xStart / pxEnd）")
    return usage


def cmd_check(image: ImageMap, cli_path, args) -> dict:
    """烧完到底成没成：一句话回答。"""
    probe = Probe(cli_path, args.sn)
    flashed = None

    if args.flash:
        found = sorted(Path(args.project).rglob("*.hex"),
                       key=lambda p: p.stat().st_mtime, reverse=True)
        if not found:
            raise ProbeError("工程目录里没有 .hex，先编译一次")
        probe.program(found[0])
        flashed = str(found[0])

    time.sleep(args.wait)

    regs = probe.regs()
    ipsr = regs.get("IPSR", 0) & 0x1FF
    pc = regs["PC"]
    symbol = image.at(pc)
    offset = (pc & ~1) - (symbol["addr"] & ~1) if symbol else 0

    if ipsr == 3:
        verdict, ok = "FAIL 崩了：卡在 HardFault", False
    elif ipsr:
        verdict, ok = f"FAIL 卡在中断 #{ipsr} {EXC_NAMES.get(ipsr, '')}".strip(), False
    elif symbol is None:
        verdict, ok = f"FAIL PC 落在 0x{pc:08X}，不像正常代码", False
    else:
        verdict, ok = "PASS 活着", True

    where = f"{symbol['name']} + 0x{offset:X}" if symbol else f"0x{pc:08X}"
    hint = line_hint(image, pc)
    if hint:
        where = f"{where}   [{hint}]"

    usage = None
    try:
        usage = _heap_usage(probe, image)
    except ProbeError:
        usage = None

    flash_region = _region(image, ("IROM", "ROM"))
    ram_region = _region(image, ("IRAM", "RAM"))

    return {
        "ok": ok,
        "verdict": verdict,
        "where": where,
        "pc": hx(pc),
        "irq": ipsr,
        "flashed": flashed,
        "heap": usage,
        "flash_percent": round(flash_region["size"] * 100.0 / flash_region["max"], 1) if flash_region and flash_region["max"] else None,
        "ram_percent": round(ram_region["size"] * 100.0 / ram_region["max"], 1) if ram_region and ram_region["max"] else None,
    }


def cmd_profile(image: ImageMap, cli_path, args) -> dict:
    """隔一会儿停一下读 PC，统计 CPU 时间花在哪个函数上。"""
    probe = Probe(cli_path, args.sn)
    deadline = time.time() + args.seconds
    hits: Counter = Counter()
    total = 0
    crashed = False
    try:
        while time.time() < deadline:
            regs = probe.regs()
            ipsr = regs.get("IPSR", 0) & 0x1FF
            pc = regs["PC"]
            if ipsr == 3:
                crashed = True
                hits["<HardFault>"] += 1
            elif ipsr:
                hits[f"<IRQ {EXC_NAMES.get(ipsr, ipsr)}>"] += 1
            else:
                symbol = image.at(pc)
                hits[symbol["name"] if symbol else f"<0x{pc:08X}>"] += 1
            total += 1
            time.sleep(args.interval / 1000.0)
    finally:
        probe.run_app()

    rows = [
        {"name": name, "samples": count, "percent": round(count * 100.0 / total, 1)}
        for name, count in hits.most_common(args.top)
    ] if total else []
    return {"seconds": args.seconds, "samples": total, "crashed": crashed, "top": rows}


def cmd_monitor(image: ImageMap, cli_path, args) -> dict:
    """守着：每隔一会儿看一眼，一崩就记下时间点和线索。"""
    probe = Probe(cli_path, args.sn)
    interval = max(2.0, float(args.interval))
    deadline = time.time() + args.minutes * 60
    start = time.time()
    stream = not getattr(args, "json", False)
    samples = 0
    crash = None

    while time.time() < deadline:
        regs = probe.regs()
        samples += 1
        ipsr = regs.get("IPSR", 0) & 0x1FF
        pc = regs["PC"]
        symbol = image.at(pc)
        elapsed = int(time.time() - start)

        if ipsr == 3 or symbol is None:
            fault = {name: probe.read_words(addr, 1)[0] for name, addr in SCB.items()}
            crash = {
                "at_seconds": elapsed,
                "pc": hx(pc),
                "sp": hx(regs.get("MSP", 0)),
                "irq": ipsr,
                "where": (f"{symbol['name']} + 0x{(pc & ~1) - (symbol['addr'] & ~1):X}"
                          if symbol else hx(pc)),
                "line": line_hint(image, pc),
                "cfsr": hx(fault["CFSR"]),
                "reasons": [text for bit, text in CFSR_BITS if fault["CFSR"] & bit],
            }
            if stream:
                print(f"[{elapsed:>5}s] 崩了：{crash['where']}   CFSR={crash['cfsr']}")
            break

        if stream:
            hint = line_hint(image, pc)
            print(f"[{elapsed:>5}s] 正常 · {symbol['name'] if symbol else hx(pc)}"
                  + (f"  [{hint}]" if hint else ""))
        time.sleep(interval)

    return {
        "minutes": args.minutes,
        "interval": interval,
        "samples": samples,
        "watched_seconds": int(time.time() - start),
        "crashed": crash is not None,
        "crash": crash,
    }


def cmd_flash(image: ImageMap, cli_path, args) -> dict:
    project = Path(args.project)
    if args.hex:
        target = Path(args.hex)
        if not target.is_file():
            raise ProbeError(f"指定的 hex 不存在：{target}")
    else:
        found = sorted(project.rglob("*.hex"), key=lambda p: p.stat().st_mtime, reverse=True)
        if not found:
            raise ProbeError(f"{project} 底下没有 .hex，先编译一次")
        target = found[0]

    probe = Probe(cli_path, args.sn)
    probe.program(target)
    return {"file": str(target), "size": target.stat().st_size}


def cmd_erase(image: ImageMap, cli_path, args) -> dict:
    if not args.yes:
        raise ProbeError("整片擦除会清掉芯片里的所有程序。确认要的话加 --yes。")
    probe = Probe(cli_path, args.sn)
    probe.erase()
    return {"ok": True, "note": "整片擦除完成"}


def cmd_diff(image: ImageMap, cli_path, args) -> dict:
    left = Path(args.left).read_bytes()
    right = Path(args.right).read_bytes()
    base = int(args.base, 0) if args.base else image.ram[0]
    changes = []
    for offset in range(0, min(len(left), len(right)) - 3, 4):
        old = int.from_bytes(left[offset:offset + 4], "little")
        new = int.from_bytes(right[offset:offset + 4], "little")
        if old == new:
            continue
        addr = base + offset
        symbol = image.at(addr)
        changes.append({
            "addr": hx(addr),
            "symbol": f"{symbol['name']} + 0x{(addr & ~1) - (symbol['addr'] & ~1):X}" if symbol else None,
            "old": hx(old),
            "new": hx(new),
        })
        if len(changes) >= args.limit:
            break
    return {"left": args.left, "right": args.right, "changed": len(changes), "changes": changes}


# --------------------------------------------------------------------------
# 芯片寄存器：STM32F1（别的系列以后再加）
# --------------------------------------------------------------------------

CHIP_F1 = {
    "rcc": 0x40021000,
    "gpio": {"A": 0x40010800, "B": 0x40010C00, "C": 0x40011000,
             "D": 0x40011400, "E": 0x40011800, "F": 0x40011C00, "G": 0x40012000},
}

RESET_FLAGS = [
    (1 << 31, "低功耗模式唤醒复位"),
    (1 << 30, "窗口看门狗复位"),
    (1 << 29, "独立看门狗复位"),
    (1 << 28, "软件复位"),
    (1 << 27, "上电 / 掉电复位"),
    (1 << 26, "复位脚被拉低"),
]

GPIO_MODE = {0: "输入", 1: "10MHz", 2: "2MHz", 3: "50MHz"}
GPIO_CNF_IN = {0: "模拟输入", 1: "浮空输入", 2: "上拉/下拉输入"}
GPIO_CNF_OUT = {0: "推挽", 1: "开漏", 2: "复用推挽", 3: "复用开漏"}

PLLMUL = {0b0000: 2, 0b0001: 3, 0b0010: 4, 0b0011: 5, 0b0100: 6, 0b0101: 7, 0b0110: 8,
          0b0111: 9, 0b1000: 10, 0b1001: 11, 0b1010: 12, 0b1011: 13, 0b1100: 14,
          0b1101: 15, 0b1110: 16, 0b1111: 16}
HPRE = {i: 1 for i in range(8)} | {8: 2, 9: 4, 10: 8, 11: 16, 12: 64, 13: 128, 14: 256, 15: 512}
PPRE = {0: 1, 1: 1, 2: 1, 3: 1, 4: 2, 5: 4, 6: 8, 7: 16}


def chip_f1(probe: "Probe") -> dict:
    family = probe.family()
    if "STM32F1" not in family:
        raise ProbeError(f"这个功能目前只认 STM32F1，你这块是 {family}")
    return CHIP_F1


def cmd_reset_reason(image: ImageMap, cli_path, args) -> dict:
    probe = Probe(cli_path, args.sn)
    chip = chip_f1(probe)
    csr = probe.read_words(chip["rcc"] + 0x24, 1)[0]
    reasons = [text for bit, text in RESET_FLAGS if csr & bit]
    return {
        "csr": hx(csr),
        "reasons": reasons,
        "note": "这些标志会一直留着，直到软件清掉（写 RMVF）" if reasons else "没有记录到任何复位标志",
    }


def cmd_pin(image: ImageMap, cli_path, args) -> dict:
    probe = Probe(cli_path, args.sn)
    chip = chip_f1(probe)
    match = re.fullmatch(r"P?([A-G])0*(\d{1,2})", args.pin.strip().upper())
    if not match:
        raise ProbeError("引脚写成 PA12 这种形式")
    port, number = match.group(1), int(match.group(2))
    if number > 15:
        raise ProbeError("引脚号只有 0-15")
    base = chip["gpio"].get(port)
    if base is None:
        raise ProbeError(f"没有 {port} 口")
    crl, crh, idr, odr = probe.read_words(base, 4)
    if number < 8:
        nibble = (crl >> (number * 4)) & 0xF
    else:
        nibble = (crh >> ((number - 8) * 4)) & 0xF
    mode_bits, cnf_bits = nibble & 0x3, (nibble >> 2) & 0x3
    if mode_bits == 0:
        config = GPIO_CNF_IN[cnf_bits]
    else:
        config = f"{GPIO_CNF_OUT[cnf_bits]}输出 {GPIO_MODE[mode_bits]}"
    return {
        "pin": f"P{port}{number}",
        "config": config,
        "level": "高" if (odr >> number) & 1 else "低",
        "idr_level": "高" if (idr >> number) & 1 else "低",
        "nibble": f"0x{nibble:X}",
        "registers": {"CRL": hx(crl), "CRH": hx(crh), "IDR": hx(idr), "ODR": hx(odr)},
    }


def cmd_clock(image: ImageMap, cli_path, args) -> dict:
    probe = Probe(cli_path, args.sn)
    chip = chip_f1(probe)
    cfgr = probe.read_words(chip["rcc"] + 0x04, 1)[0]
    cr = probe.read_words(chip["rcc"], 1)[0]

    source = ["HSI", "HSE", "PLL", "保留"][cfgr & 0x3]
    hse_on = bool(cr & (1 << 16))
    hse_value = args.hse

    if source == "PLL":
        pll_src = "HSE" if cfgr & (1 << 16) else "HSI/2"
        base = hse_value if cfgr & (1 << 16) else 4.0
        if cfgr & (1 << 17):
            base /= 2
        multiplier = PLLMUL.get((cfgr >> 18) & 0xF, 2)
        sysclk = base * multiplier
    elif source == "HSE":
        multiplier = 1
        sysclk = hse_value
    else:
        multiplier = 1
        sysclk = 8.0

    hclk = sysclk / HPRE.get((cfgr >> 4) & 0xF, 1)
    pclk1 = hclk / PPRE.get((cfgr >> 8) & 0x7, 1)
    pclk2 = hclk / PPRE.get((cfgr >> 11) & 0x7, 1)
    usb = hclk if cfgr & (1 << 22) else hclk / 1.5

    return {
        "source": source,
        "hse_on": hse_on,
        "hse_assumed": hse_value,
        "multiplier": multiplier,
        "sysclk": sysclk,
        "hclk": hclk,
        "pclk1": pclk1,
        "pclk2": pclk2,
        "usbclk": usb,
        "cfgr": hx(cfgr),
    }


# --------------------------------------------------------------------------
# 编译与选项字节
# --------------------------------------------------------------------------

UV4_CANDIDATES = [
    r"%ProgramFiles(x86)%\Keil_v5\UV4\UV4.exe",
    r"%ProgramFiles%\Keil_v5\UV4\UV4.exe",
    r"C:\Keil_v5\UV4\UV4.exe",
]

BUILD_ISSUE = re.compile(
    r"^(?P<file>[^()]+?)\((?P<line>\d+)\):\s*(?P<kind>error|warning):\s*"
    r"(?:#(?P<code>\d+):\s*)?(?P<text>.*)$"
)
LINK_ISSUE = re.compile(
    r"^(?P<kind>Error|Warning):\s*(?P<code>L\d+[A-Z]*):\s*(?P<text>.*)$"
)


def find_uv4(explicit: str | None) -> Path:
    if explicit:
        p = Path(explicit)
        if p.is_file():
            return p
        raise ProbeError(f"指定的 UV4 不存在：{p}")
    from_env = os.environ.get("UV4")
    if from_env and Path(from_env).is_file():
        return Path(from_env)
    from_local = load_local_config().get("uv4")
    if from_local and Path(from_local).is_file():
        return Path(from_local)
    for candidate in UV4_CANDIDATES:
        expanded = os.path.expandvars(candidate)
        if Path(expanded).is_file():
            return Path(expanded)
    found = shutil.which("UV4.exe")
    if found:
        return Path(found)
    raise ProbeError(
        "找不到 UV4.exe（Keil 的命令行编译器）。用 --uv4 指定，"
        "或设环境变量 UV4，或在 probe.local.json 里写 {\"uv4\": \"D:\\\\Keil_v5\\\\UV4\\\\UV4.exe\"}"
    )


def cmd_build(image: ImageMap, cli_path, args) -> dict:
    project_dir = Path(args.project)
    projects = sorted(project_dir.rglob("*.uvprojx"),
                      key=lambda p: p.stat().st_mtime, reverse=True)
    if not projects:
        raise ProbeError(f"{project_dir} 底下没有 .uvprojx")
    project = projects[0]
    uv4 = find_uv4(getattr(args, "uv4", None))

    log_path = image.path.with_name(image.path.stem + ".build_log.htm")
    before = log_path.stat().st_mtime if log_path.is_file() else 0

    flag = "-r" if args.rebuild else "-b"
    cmd = [str(uv4), flag, project.name, "-j0"]
    try:
        done = subprocess.run(cmd, cwd=str(project.parent), capture_output=True,
                              text=True, encoding="utf-8", errors="replace", timeout=600)
    except subprocess.TimeoutExpired:
        raise ProbeError("编译超时（10 分钟）")

    errors: list[dict] = []
    warnings: list[dict] = []
    log_seen = log_path.is_file() and log_path.stat().st_mtime > before
    if log_seen:
        text = log_path.read_text(encoding="utf-8", errors="replace")
        for raw in text.splitlines():
            line = raw.strip()
            match = BUILD_ISSUE.match(line)
            if match:
                item = {
                    "file": match.group("file").split("\\")[-1],
                    "line": int(match.group("line")),
                    "code": match.group("code"),
                    "text": match.group("text").strip(),
                }
                (errors if match.group("kind") == "error" else warnings).append(item)
                continue
            match = LINK_ISSUE.match(line)
            if match:
                item = {"file": None, "line": None, "code": match.group("code"),
                        "text": match.group("text").strip()}
                (errors if match.group("kind") == "Error" else warnings).append(item)

    hint = None
    if done.returncode == 41 or (not log_seen and done.returncode != 0):
        hint = ("UV4 的批处理在含空格的路径上会静默失败（返回 41）。"
                "把工程挪到不带空格的路径，或者用 probe 的编译前先复制到临时目录。")

    return {
        "ok": done.returncode == 0 and not errors,
        "project": str(project),
        "action": "rebuild" if args.rebuild else "build",
        "exit_code": done.returncode,
        "log_seen": log_seen,
        "errors": errors,
        "warnings": warnings,
        "hint": hint,
    }


def cmd_ob(image: ImageMap, cli_path, args) -> dict:
    probe = Probe(cli_path, args.sn)
    out = probe._body(probe._run(["-rOB"]))
    fields: dict[str, str] = {}
    for line in out.splitlines():
        if ":" not in line:
            continue
        key, _, value = line.partition(":")
        key, value = key.strip(), value.strip()
        if key and value:
            fields[key] = value
    rdp = fields.get("RDP", "?")
    return {
        "fields": fields,
        "rdp": rdp,
        "locked": "DISABLED" not in rdp.upper(),
        "flash_writable": fields.get("WRP", "").upper() in ("0XFFFFFFFF", "0xFFFFFFFF", "NONE", ""),
    }


# --------------------------------------------------------------------------
# 输出
# --------------------------------------------------------------------------

def print_human(verb: str, data: dict) -> None:
    if verb == "info":
        print(f"probe {data['version']}")
        print(f"  工程 .map : {data['map']}")
        print(f"  符号数    : {data['symbols']}")
        print(f"  RAM       : {data['ram']['base']} ~ +{data['ram']['size']} 字节")
        print(f"  ST-LINK   : {data['cli'] or '没找到'}")
        if data["probe"]:
            for line in (data["probe"] if isinstance(data["probe"], list) else [data["probe"]]):
                if line:
                    print(f"            {line}")

    elif verb == "where":
        print("=== 现在在哪 ===")
        print(f"  结论   : {data['verdict']}")
        print(f"  位置   : {data['where']}")
        print(f"  PC     : {data['pc']}")
        print(f"  主栈   : {data['msp']}")
        print(f"  任务栈 : {data['psp']}")
        print(f"  返回   : {data['lr']}")

    elif verb == "why":
        if not data["crashed"]:
            print(data["note"])
        elif not data.get("frame_trusted", True):
            print("=== 为什么崩 ===")
            print(f"  崩在哪   : 查不到 —— {data['trust_note']}")
            for reason in data["reasons"]:
                print(f"  线索     : {reason}")
            print(f"  栈指针   : {data['sp']}（{data['stack']}）")
            print(f"  硬件记录 : " + "  ".join(f"{k}={v}" for k, v in data["fault_registers"].items()))
            print("  说明     : 现场已经被破坏，只能给到硬件寄存器这一层线索")
        else:
            print("=== 为什么崩 ===")
            target = data["pc_symbol"] or f"{data['pc']}（不在 Flash 代码区）"
            if data.get("pc_line"):
                target += f"   [{data['pc_line']}]"
            print(f"  崩在哪   : {target}")
            if data["caller_symbol"]:
                tail = f"   [{data['caller_line']}]" if data.get("caller_line") else ""
                print(f"  谁跳过去 : {data['caller_symbol']}{tail}   (LR = {data['caller']})")
            else:
                print(f"  上一跳   : {data['caller']}")
            for reason in data["reasons"]:
                print(f"  原因     : {reason}")
            if data["faulting_address"]:
                print(f"  出事地址 : {data['faulting_address']}")
            print(f"  出错栈   : {data['stack']} @ {data['sp']}")
            print(f"  硬件记录 : " + "  ".join(f"{k}={v}" for k, v in data["fault_registers"].items()))
            print(f"  出事前   : LR={data['frame']['lr']}  R0={data['frame']['r0']}  R1={data['frame']['r1']}  R2={data['frame']['r2']}")

    elif verb == "peek":
        print(f"{data['symbol']}  ({data['addr']}, {data['size']} 字节, 按 {data['type']} 看)")
        for line in render(data["values"], data["type"]):
            print(line)

    elif verb == "sym":
        print(f"匹配 {data['count']} 个（显示前 {len(data['symbols'])} 个）：")
        for s in data["symbols"]:
            print(f"  {s['name']:<34} {s['addr']}  {s['size']:>6} 字节  {s['obj']}")

    elif verb == "snap":
        print(f"抓了 {data['bytes']} 字节 @{data['base']} -> {data['file']}")

    elif verb == "watch":
        print(f"{data['symbol']}  ({data['addr']})")
        for s in data["samples"]:
            mark = "  <- 变了" if s["changed"] else ""
            print(f"  t={s['t']:>5}s  {s['value']}{mark}")

    elif verb == "size":
        print(f"=== 占用（{Path(data['map']).name}）===")
        for row in data["regions"]:
            bar_len = int(row["percent"] / 5)
            bar = "#" * bar_len + "." * (20 - bar_len)
            print(f"  {row['name']:<6} {row['used']:>6} / {row['total']:<6} 字节  "
                  f"[{bar}] {row['percent']:>5.1f}%")

    elif verb == "volt":
        print("=== 板子状态 ===")
        print(f"  供电电压 : {data['voltage'] or '读不到'}")
        print(f"  芯片型号 : {data['device'] or '读不到'}")
        print(f"  调试器   : SN {data['sn'] or '?'}  FW {data['firmware'] or '?'}")

    elif verb == "reset":
        print("复位完成，程序重新开始跑。")

    elif verb == "regs":
        for name, value in data["registers"].items():
            print(f"  {name:<5} = {value}")

    elif verb == "str":
        print(f"{data['symbol']}  ({data['addr']}) = \"{data['text']}\"")

    elif verb == "mem":
        print(f"{data['addr']} 起 {data['count']} 个字：")
        for index, word in enumerate(data["words"]):
            addr = int(data["addr"], 16) + index * 4
            print(f"  {hx(addr)} : {word}")

    elif verb == "heap":
        print("=== FreeRTOS 堆 ===")
        print(f"  总量   : {data['total']} 字节")
        print(f"  已用   : {data['used']} 字节")
        print(f"  空闲   : {data['free']} 字节，{data['free_blocks']} 块")
        print(f"  最大块 : {data['largest_free']} 字节"
              + ("   ← 再要一块比这大的就分配失败" if data["largest_free"] else ""))
        if data["total"] and data["used"] * 100.0 / data["total"] > 80:
            print("  注意   : 堆快用满了，考虑调大 configTOTAL_HEAP_SIZE")

    elif verb == "flash":
        print(f"烧好了：{data['file']}")

    elif verb == "erase":
        print(data["note"])

    elif verb == "diff":
        print(f"两次快照相差 {data['changed']} 处" + ("（只显示前几条）" if data["changed"] else ""))
        for change in data["changes"]:
            where = change["symbol"] or "（没对应到变量）"
            print(f"  {change['addr']}  {where}   {change['old']} -> {change['new']}")

    elif verb == "check":
        print(f"=== 自检 ===")
        if data["flashed"]:
            print(f"  烧写     : {data['flashed']}")
        print(f"  结论     : {data['verdict']}")
        print(f"  现在在   : {data['where']}   ({data['pc']})")
        if data["heap"]:
            h = data["heap"]
            print(f"  堆       : {h['used']}/{h['total']} 字节已用，最大可用块 {h['largest_free']}")
        if data["ram_percent"] is not None:
            print(f"  占用     : Flash {data['flash_percent']}%  RAM {data['ram_percent']}%")

    elif verb == "profile":
        print(f"=== CPU 采样（{data['seconds']} 秒 / {data['samples']} 个样本）===")
        if data["crashed"]:
            print("  注意：采样期间发现 HardFault，程序崩了")
        for row in data["top"]:
            bar = "#" * max(1, int(row["percent"] / 4))
            print(f"  {row['name']:<34} {row['percent']:>5.1f}%  {bar}")

    elif verb == "reset_reason":
        print("=== 上次为什么重启 ===")
        print(f"  复位标志 : {data['csr']}")
        if data["reasons"]:
            for reason in data["reasons"]:
                print(f"  原因     : {reason}")
        else:
            print(f"  原因     : {data['note']}")

    elif verb == "pin":
        print(f"=== {data['pin']} ===")
        print(f"  配置 : {data['config']}")
        print(f"  输出 : {data['level']}（ODR）")
        print(f"  读回 : {data['idr_level']}（IDR）")

    elif verb == "clock":
        print("=== 时钟 ===")
        print(f"  时钟源 : {data['source']}" + (f" ×{data['multiplier']}" if data["multiplier"] > 1 else ""))
        print(f"  SYSCLK : {data['sysclk']:g} MHz")
        print(f"  HCLK   : {data['hclk']:g} MHz")
        print(f"  PCLK1  : {data['pclk1']:g} MHz  (APB1)")
        print(f"  PCLK2  : {data['pclk2']:g} MHz  (APB2)")
        print(f"  USB    : {data['usbclk']:g} MHz")
        if not data["hse_on"]:
            print("  注意   : HSE 没使能，用的是内部晶振")
        else:
            print(f"  说明   : HSE 按 {data['hse_assumed']:g} MHz 算的，不是的话加 --hse")

    elif verb == "build":
        print(f"=== 编译（{'全量' if data['action'] == 'rebuild' else '增量'}）===")
        print(f"  结果 : {'通过' if data['ok'] else '失败'}   退出码 {data['exit_code']}")
        for item in data["errors"][:12]:
            where = f"{item['file']}:{item['line']}" if item["file"] else "(链接)"
            code = f"{item['code']} " if item["code"] else ""
            print(f"  error  {where:<24} {code}{item['text']}")
        for item in data["warnings"][:8]:
            where = f"{item['file']}:{item['line']}" if item["file"] else "(链接)"
            code = f"{item['code']} " if item["code"] else ""
            print(f"  warn   {where:<24} {code}{item['text']}")
        if not data["log_seen"]:
            print("  说明 : 没找到这次的编译日志")
        if data["hint"]:
            print(f"  提示 : {data['hint']}")

    elif verb == "ob":
        print("=== 选项字节 ===")
        for key, value in data["fields"].items():
            print(f"  {key:<12} {value}")
        print(f"  读保护 : {'已开启（芯片被锁住）' if data['locked'] else '关闭（正常）'}")
        if data["locked"]:
            print("  注意   : 解除读保护会整片擦除，程序会没")

    elif verb == "monitor":
        if data["crashed"]:
            crash = data["crash"]
            print(f"崩了：第 {crash['at_seconds']} 秒，{crash['where']}"
                  + (f"   [{crash['line']}]" if crash["line"] else ""))
            print(f"  PC={crash['pc']}  SP={crash['sp']}  CFSR={crash['cfsr']}")
            if crash["reasons"]:
                print(f"  线索：{'；'.join(crash['reasons'])}")
        else:
            print(f"盯了 {data['watched_seconds']} 秒（采样 {data['samples']} 次），没崩")


# --------------------------------------------------------------------------
# main
# --------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("-p", "--project", default=argparse.SUPPRESS,
                        help="Keil 工程目录（默认：自动往上层找）")
    common.add_argument("--map", default=argparse.SUPPRESS, help="直接指定 .map")
    common.add_argument("--cli", default=argparse.SUPPRESS, help="直接指定 ST-LINK_CLI.exe")
    common.add_argument("--sn", default=argparse.SUPPRESS, help="板子不止一块时指定序列号")
    common.add_argument("--json", action="store_true", default=argparse.SUPPRESS,
                        help="输出 JSON，给 agent 用")
    common.add_argument("--save", default=argparse.SUPPRESS, help="同时把结果存一份 UTF-8 文本")

    parser = argparse.ArgumentParser(
        prog="probe.py", parents=[common],
        description="单片机运行时探针：不开 IDE 就能看板子在干什么。",
    )
    sub = parser.add_subparsers(dest="verb", required=True)

    def add(name: str, help_text: str) -> argparse.ArgumentParser:
        return sub.add_parser(name, parents=[common], help=help_text)

    add("info", "看看认到了什么")
    add("where", "它现在跑到哪了")
    add("why", "崩了的话，查为什么崩")
    add("size", "Flash / RAM 用了多少")
    add("volt", "量一下板子的供电电压")
    add("reset", "复位板子")
    add("regs", "看全部寄存器")
    add("reset_reason", "上次为什么重启")
    check = add("check", "烧完到底成没成：一句话判定")
    check.add_argument("--flash", action="store_true", help="先烧最新的 hex")
    check.add_argument("--wait", type=float, default=3.0, help="烧完等几秒再判")

    prof = add("profile", "采样看 CPU 时间花在哪个函数")
    prof.add_argument("--seconds", type=float, default=10.0)
    prof.add_argument("--interval", type=int, default=100)
    prof.add_argument("--top", type=int, default=8)

    pin_cmd = add("pin", "看一个引脚现在什么状态")
    pin_cmd.add_argument("pin", metavar="PA12")

    clock_cmd = add("clock", "算实际主频")
    clock_cmd.add_argument("--hse", type=float, default=8.0, help="外部晶振频率，默认 8MHz")

    build_cmd = add("build", "编译，并把错误变成结构化列表")
    build_cmd.add_argument("--rebuild", action="store_true", help="全量重编")
    build_cmd.add_argument("--uv4", help="UV4.exe 路径")

    add("ob", "看选项字节和读保护")

    mon = add("monitor", "守着板子，一崩就记下现场")
    mon.add_argument("--minutes", type=float, default=10.0)
    mon.add_argument("--interval", type=float, default=10.0, help="每隔几秒看一次")

    flash = add("flash", "把最新的 hex 烧进去（不用开 Keil）")
    flash.add_argument("--hex")

    erase = add("erase", "整片擦除（烧不进去时救急）")
    erase.add_argument("--yes", action="store_true")

    text = add("str", "读一个字符串")
    text.add_argument("name")
    text.add_argument("--max", type=int, default=0)

    mem = add("mem", "看任意地址的内容")
    mem.add_argument("address")
    mem.add_argument("--count", type=int, default=8)

    heap = add("heap", "看 FreeRTOS 堆用了多少、碎不碎")

    dif = add("diff", "对比两次 snap 抓的内存")
    dif.add_argument("left")
    dif.add_argument("right")
    dif.add_argument("--base")
    dif.add_argument("--limit", type=int, default=20)

    peek = add("peek", "看一个变量")
    peek.add_argument("name")
    peek.add_argument("--count", type=int, default=0)
    peek.add_argument("--type", choices=sorted(TYPE_WIDTH), default="u32")

    sym = add("sym", "搜符号")
    sym.add_argument("pattern")
    sym.add_argument("--limit", type=int, default=40)

    snap = add("snap", "把内存抓下来")
    snap.add_argument("--size", type=int, default=0)
    snap.add_argument("--out")

    watch = add("watch", "盯着一个变量看变化")
    watch.add_argument("name")
    watch.add_argument("--times", type=int, default=5)
    watch.add_argument("--interval", type=int, default=1000)

    return parser


def guess_project(start: Path) -> Path:
    """从当前目录往上找工程：有 .uvprojx / .map 的那一层就是。"""
    here = start.resolve()
    for candidate in [here, *here.parents][:5]:
        if candidate.is_dir() and (
            any(candidate.glob("*.uvprojx")) or any(candidate.glob("*.map"))
        ):
            return candidate
    return here


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
            sys.stderr.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass

    parser = build_parser()
    args, extra = parser.parse_known_args(argv)

    # 宽容一点：多出来的、长得像目录的参数，当作工程目录
    leftovers = []
    for token in extra:
        if not token.startswith("-") and Path(token).expanduser().is_dir() \
                and not getattr(args, "project", None):
            args.project = token
        else:
            leftovers.append(token)
    if leftovers:
        parser.error("不认识的参数：" + " ".join(leftovers))

    for name, fallback in (("project", None), ("map", None), ("cli", None),
                           ("sn", None), ("save", None)):
        if not hasattr(args, name):
            setattr(args, name, fallback)
    if not hasattr(args, "json"):
        args.json = False

    if not args.project:
        args.project = str(guess_project(Path.cwd()))

    try:
        image = ImageMap(find_map(args.project, args.map))
    except ProbeError as exc:
        print(f"出错：{exc}")
        return 2

    cli_path = None
    try:
        cli_path = find_cli(args.cli)
    except ProbeError as exc:
        if args.verb == "info":
            cli_path = None
        else:
            print(f"出错：{exc}")
            return 2

    handlers = {
        "info": cmd_info, "where": cmd_where, "why": cmd_why, "peek": cmd_peek,
        "sym": cmd_sym, "snap": cmd_snap, "watch": cmd_watch,
        "size": cmd_size, "volt": cmd_volt, "reset": cmd_reset, "regs": cmd_regs,
        "str": cmd_str, "mem": cmd_mem, "heap": cmd_heap, "flash": cmd_flash,
        "erase": cmd_erase, "diff": cmd_diff, "check": cmd_check, "profile": cmd_profile,
        "reset_reason": cmd_reset_reason, "pin": cmd_pin, "clock": cmd_clock,
        "build": cmd_build, "ob": cmd_ob, "monitor": cmd_monitor,
    }
    try:
        data = handlers[args.verb](image, cli_path, args)
    except ProbeError as exc:
        print(f"出错：{exc}")
        return 1

    if args.json:
        text = json.dumps({"tool": "probe", "schema": 1, "verb": args.verb, **data},
                          ensure_ascii=False, indent=2)
        print(text)
    else:
        buffer = io.StringIO()
        with contextlib.redirect_stdout(buffer):
            print_human(args.verb, data)
        text = buffer.getvalue()
        print(text, end="")

    if args.save:
        Path(args.save).write_text(text, encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
