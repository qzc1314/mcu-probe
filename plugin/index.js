/**
 * dsh-mcu-probe — let the agent talk to a real STM32 board over ST-LINK
 * without opening Keil.
 *
 * This plugin is deliberately thin: it only forwards a tool call to probe.py,
 * which is a plain Python script with no DSH dependency at all. If a Harness
 * upgrade ever breaks this file, the CLI keeps working and only the forwarding
 * needs a touch.
 */
import { spawn } from 'node:child_process'
import path from 'node:path'
import { fileURLToPath } from 'node:url'

export const name = 'mcu-probe'
export const inject = ['tools']

const HERE = path.dirname(fileURLToPath(import.meta.url))
const PROBE = path.join(HERE, 'probe.py')
const TIMEOUT_MS = 90_000

const ACTIONS = [
  'info', 'where', 'why', 'size', 'heap', 'peek', 'str', 'mem', 'sym',
  'snap', 'diff', 'watch', 'regs', 'volt', 'reset', 'flash', 'erase',
  'check', 'profile', 'build', 'reset_reason', 'pin', 'clock', 'ob', 'monitor',
]

/* ---------- tool schema helpers (same shape the bundled plugins use) ---------- */

function normalizeNode(node) {
  if (!node || typeof node !== 'object' || Array.isArray(node)) return node
  const { required, properties, items, ...rest } = node
  const result = { ...rest }
  const requiredNames = []
  if (properties && typeof properties === 'object') {
    result.properties = {}
    for (const [key, child] of Object.entries(properties)) {
      const normalized = normalizeNode(child)
      if (normalized && normalized.__required === true) {
        delete normalized.__required
        requiredNames.push(key)
      }
      result.properties[key] = normalized
    }
  }
  if (items) result.items = normalizeNode(items)
  if (Array.isArray(required)) result.required = required
  else if (required === true) result.__required = true
  else if (requiredNames.length > 0) result.required = requiredNames
  return result
}

function compactSchema(spec) {
  if (!spec || typeof spec !== 'object' || Array.isArray(spec)) {
    return { type: 'object', properties: {}, additionalProperties: false }
  }
  if (spec.type === 'object' || Array.isArray(spec.oneOf)) return normalizeNode(spec)
  const properties = {}
  const required = []
  for (const [key, value] of Object.entries(spec)) {
    const node = normalizeNode(value)
    if (node.__required === true) {
      delete node.__required
      required.push(key)
    }
    properties[key] = node
  }
  return {
    type: 'object',
    properties,
    ...(required.length > 0 ? { required } : {}),
    additionalProperties: false,
  }
}

function defineTool(spec) {
  return {
    ...spec,
    parameters: compactSchema(spec.parameters),
    output: { ...spec.output, schema: compactSchema(spec.output.schema) },
  }
}

const LOOSE_OUTPUT = { type: 'object', additionalProperties: true }

/* --------------------------------- process --------------------------------- */

function pythonCandidates() {
  const explicit = process.env.DSH_PYTHON
  if (explicit) return [[explicit, []]]
  return [['python', []], ['py', ['-3']]]
}

function run(cmd, argv, signal, timeoutMs) {
  return new Promise((resolve, reject) => {
    const child = spawn(cmd, argv, { windowsHide: true, stdio: ['ignore', 'pipe', 'pipe'] })
    let out = ''
    let err = ''
    const timer = setTimeout(() => {
      child.kill()
      reject(new Error('probe.py 超时没返回'))
    }, timeoutMs || TIMEOUT_MS)
    const done = (fn, value) => {
      clearTimeout(timer)
      fn(value)
    }
    child.stdout.on('data', (chunk) => { out += chunk })
    child.stderr.on('data', (chunk) => { err += chunk })
    child.on('error', (error) => done(reject, error))
    child.on('close', (code) => done(resolve, { code, out, err }))
    if (signal && typeof signal.addEventListener === 'function') {
      signal.addEventListener('abort', () => {
        clearTimeout(timer)
        child.kill()
      }, { once: true })
    }
  })
}

async function runProbe(argv, signal, timeoutMs) {
  let missing = null
  for (const [cmd, extra] of pythonCandidates()) {
    let result
    try {
      result = await run(cmd, [...extra, PROBE, ...argv], signal, timeoutMs)
    } catch (error) {
      if (error && (error.code === 'ENOENT' || /ENOENT/.test(String(error.message)))) {
        missing = error
        continue
      }
      throw error
    }
    if (result.code !== 0) {
      const detail = (result.err.trim() || result.out.trim() || `probe.py 退出码 ${result.code}`)
      throw new Error(detail)
    }
    return result.out
  }
  throw new Error(`找不到 Python 3（${missing ? missing.message : 'python / py 都不可用'}）。装一个，或设置环境变量 DSH_PYTHON 指向它。`)
}

/* ---------------------------------- argv ---------------------------------- */

function buildArgv(args) {
  const action = args.action
  const argv = [action]

  switch (action) {
    case 'peek':
    case 'str':
    case 'watch':
      if (!args.symbol) throw new Error(`${action} 需要 symbol`)
      argv.push(args.symbol)
      if (action === 'peek') {
        if (Number.isInteger(args.count)) argv.push('--count', String(args.count))
        if (args.type) argv.push('--type', args.type)
      }
      if (action === 'watch') {
        if (Number.isInteger(args.times)) argv.push('--times', String(args.times))
        if (Number.isInteger(args.interval)) argv.push('--interval', String(args.interval))
      }
      break
    case 'sym':
      if (!args.symbol) throw new Error('sym 需要 symbol 作为搜索词')
      argv.push(args.symbol)
      break
    case 'mem':
      if (!args.address) throw new Error('mem 需要 address，例如 0x20000000')
      argv.push(args.address)
      if (Number.isInteger(args.count)) argv.push('--count', String(args.count))
      break
    case 'snap':
      if (Number.isInteger(args.count)) argv.push('--size', String(args.count))
      break
    case 'diff':
      if (!args.left || !args.right) throw new Error('diff 需要 left 和 right 两个 bin 路径')
      argv.push(args.left, args.right)
      break
    case 'erase':
      if (args.confirm !== true) throw new Error('erase 会擦掉整片芯片。确认要擦请传 confirm: true')
      argv.push('--yes')
      break
    case 'check':
      if (args.flash === true) argv.push('--flash')
      if (typeof args.wait === 'number') argv.push('--wait', String(args.wait))
      break
    case 'profile':
      if (typeof args.seconds === 'number') argv.push('--seconds', String(args.seconds))
      if (Number.isInteger(args.interval)) argv.push('--interval', String(args.interval))
      if (Number.isInteger(args.top)) argv.push('--top', String(args.top))
      break
    case 'build':
      if (args.rebuild === true) argv.push('--rebuild')
      break
    case 'pin':
      if (!args.pin) throw new Error('pin 需要 pin，例如 PA12')
      argv.push(args.pin)
      break
    case 'clock':
      if (typeof args.hse === 'number') argv.push('--hse', String(args.hse))
      break
    case 'monitor':
      if (typeof args.minutes === 'number') argv.push('--minutes', String(args.minutes))
      if (typeof args.interval === 'number') argv.push('--interval', String(args.interval))
      break
    default:
      break
  }

  argv.push('--json', '-p', args.project)
  return argv
}

/* -------------------------------- summaries -------------------------------- */

function summarize(action, data) {
  switch (action) {
    case 'where':
      return `${data.verdict} — ${data.where} (${data.pc})`
    case 'why':
      return data.crashed
        ? `崩在 ${data.pc_symbol || data.pc}，来自 ${data.caller_symbol || data.caller}`
          + (data.caller_line ? ` (${data.caller_line})` : '')
          + (data.reasons.length ? `；${data.reasons.join('；')}` : '')
        : data.note
    case 'size':
      return data.regions.map((r) => `${r.name} ${r.percent}%`).join(' / ') || '没有区域信息'
    case 'heap':
      return `堆 ${data.used}/${data.total} 字节已用，空闲 ${data.free} 字节（${data.free_blocks} 块），最大块 ${data.largest_free}`
    case 'peek':
      return `${data.symbol} = ${data.values.slice(0, 8).join(', ')}${data.values.length > 8 ? ' …' : ''}`
    case 'str':
      return `${data.symbol} = "${data.text}"`
    case 'mem':
      return `${data.addr} 起 ${data.count} 个字：${data.words.slice(0, 8).join(' ')}`
    case 'sym':
      return `匹配 ${data.count} 个符号`
    case 'snap':
      return `抓了 ${data.bytes} 字节到 ${data.file}`
    case 'diff':
      return `${data.changed} 处不同`
    case 'regs':
      return `PC=${data.registers.PC} SP=${data.registers.R13 ?? '?'}`
    case 'volt':
      return `${data.voltage ?? '电压读不到'} / ${data.device ?? '芯片未知'}`
    case 'reset':
      return '已复位'
    case 'flash':
      return `烧好了 ${data.file}`
    case 'erase':
      return '整片擦除完成'
    case 'check':
      return `${data.verdict} — ${data.where}` + (data.heap ? `；堆 ${data.heap.used}/${data.heap.total}` : '')
    case 'profile':
      return data.top.length
        ? `CPU 热点：${data.top.slice(0, 3).map((r) => `${r.name} ${r.percent}%`).join('，')}`
        : '采样期间没拿到样本'
    case 'build':
      return data.ok
        ? `编译通过${data.warnings.length ? `，${data.warnings.length} 条警告` : ''}`
        : `编译失败：${data.errors.slice(0, 2).map((e) => `${e.file || '链接'}:${e.line || ''} ${e.text}`).join('；')}`
    case 'reset_reason':
      return data.reasons.length ? `上次复位原因：${data.reasons.join('、')}` : data.note
    case 'pin':
      return `${data.pin} ${data.config}，输出${data.level}，读回${data.idr_level}`
    case 'clock':
      return `SYSCLK ${data.sysclk} MHz（HCLK ${data.hclk}，APB1 ${data.pclk1}）`
    case 'ob':
      return data.locked ? `读保护已开启：${data.rdp}` : '读保护关闭，选项字节正常'
    case 'monitor':
      if (!data.crashed) return `盯了 ${data.watched_seconds} 秒（${data.samples} 次采样），没崩`
      {
        const c = data.crash
        return `第 ${c.at_seconds} 秒崩了：${c.where}${c.line ? ` (${c.line})` : ''}，CFSR=${c.cfsr}`
      }
    case 'info':
      return `${path.basename(data.map)}：${data.symbols} 个符号，RAM ${data.ram.size} 字节`
    default:
      return action
  }
}

function renderText(value) {
  const { summary, result } = value ?? {}
  const details = result ? JSON.stringify(result, null, 2) : ''
  return [{ type: 'text', text: [summary, details].filter(Boolean).join('\n\n') || 'done' }]
}

/* ---------------------------------- apply --------------------------------- */

export function apply(ctx, config = {}) {
  const tool = defineTool({
    name: 'mcu_probe',
    description:
      'Ask a real STM32 board what it is doing over ST-LINK, without Keil. '
      + 'where = where the CPU is right now and whether it crashed; why = if it crashed, the faulting '
      + 'address, which function jumped there and the hardware fault reason; peek/str/mem = variable, '
      + 'string or raw memory values; heap = FreeRTOS heap usage and fragmentation; size = Flash/RAM '
      + 'usage; check = flash and answer in one line whether the new build is alive (good after every '
      + 'edit); profile = sample the PC for a few seconds and report where CPU time goes; watch = sample '
      + 'a variable over time (the user can only describe a symptom, so use this to observe); snap/diff = '
      + 'capture RAM and compare two captures to see what changed; sym = search the symbol table; '
      + 'volt = target voltage and chip; build = compile with Keil and return structured errors; '
      + 'reset_reason = why the chip last restarted (power, watchdog, software); pin = one pin\'s mode '
      + 'and level; clock = the real SYSCLK/APB frequencies; ob = option bytes and read protection; '
      + 'reset/flash/erase = reset, program the newest .hex, or mass erase. Needs a Keil project '
      + 'directory (it reads the .map) and an ST-LINK probe.',
    parameters: {
      action: {
        type: 'string',
        required: true,
        enum: ACTIONS,
        description: 'What to do.',
      },
      project: {
        type: 'string',
        required: true,
        description: 'Keil project directory; probe.py finds the newest .map under it.',
      },
      symbol: {
        type: 'string',
        description: 'Symbol name for peek/str/watch, or a search word for sym.',
      },
      address: {
        type: 'string',
        description: 'For mem: hex address such as 0x20000000.',
      },
      count: {
        type: 'integer',
        description: 'For peek/mem: how many values or words. For snap: how many bytes.',
      },
      type: {
        type: 'string',
        enum: ['u8', 'u16', 'u32', 's32', 'f32'],
        description: 'For peek: how to decode the bytes. Default u32.',
      },
      times: {
        type: 'integer',
        description: 'For watch: how many samples. Default 5.',
      },
      interval: {
        type: 'integer',
        description: 'For watch: milliseconds between samples. Default 1000.',
      },
      left: { type: 'string', description: 'For diff: the first .bin from snap.' },
      right: { type: 'string', description: 'For diff: the second .bin from snap.' },
      confirm: {
        type: 'boolean',
        description: 'For erase only: mass erase wipes the chip, so it must be true.',
      },
      flash: {
        type: 'boolean',
        description: 'For check: program the newest .hex before judging.',
      },
      wait: {
        type: 'number',
        description: 'For check: seconds to wait after flashing before judging. Default 3.',
      },
      seconds: {
        type: 'number',
        description: 'For profile: how many seconds to sample. Default 10.',
      },
      top: {
        type: 'integer',
        description: 'For profile: how many hot functions to report. Default 8.',
      },
      pin: {
        type: 'string',
        description: 'For pin: which pin, such as PA12.',
      },
      rebuild: {
        type: 'boolean',
        description: 'For build: rebuild everything instead of an incremental build.',
      },
      hse: {
        type: 'number',
        description: 'For clock: crystal frequency in MHz, default 8.',
      },
      minutes: {
        type: 'number',
        description: 'For monitor: how many minutes to keep watching. Default 10. '
          + 'Heads up: this one call blocks for that long, so pick the shortest window that fits.',
      },
    },
    output: { schema: LOOSE_OUTPUT, render: (_args, value) => renderText(value) },
    isConcurrencySafe: () => false,
    async execute(args, exec) {
      const argv = buildArgv(args)
      ctx.logger?.debug?.(`mcu-probe: probe.py ${argv.join(' ')}`)
      // 长任务要按「实际会用多少时间」放宽超时：参数没传时 probe.py 会走默认值，
      // 所以这里必须按默认值兜底，否则 monitor 还没跑完就被 90 秒砍掉。
      const seconds = Math.max(Number(args.seconds) || 0, args.action === 'profile' ? 10 : 0)
      const minutes = Math.max(Number(args.minutes) || 0, args.action === 'monitor' ? 10 : 0)
      const budget = TIMEOUT_MS + seconds * 1000 + minutes * 60_000
      const text = await runProbe(argv, exec?.signal, budget)
      let data
      try {
        data = JSON.parse(text)
      } catch {
        throw new Error(`probe.py 的输出不是 JSON：${text.slice(0, 300)}`)
      }
      return { summary: summarize(args.action, data), result: data }
    },
  })

  ctx.effect(() => ctx.tools.register(tool))
}
