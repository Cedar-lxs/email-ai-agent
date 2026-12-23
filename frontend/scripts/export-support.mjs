import { createHash } from 'node:crypto'
import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import vue from '@vitejs/plugin-vue'
import { build } from 'vite'

// 以导出脚本所在目录解析前端根目录、源码别名和离线入口，避免依赖调用目录。
const root = fileURLToPath(new URL('../', import.meta.url))
const source = fileURLToPath(new URL('../src', import.meta.url))
const entry = fileURLToPath(new URL('../src/report-entry.js', import.meta.url))
// 从标准输入读取导出程序提供的统计快照。
const report = JSON.parse(readFileSync(0, 'utf8'))

// 不读工作台的 Vite 配置或环境变量，所有产物只保存在内存中。
const { output } = await build({
  root,
  configFile: false,
  envFile: false,
  publicDir: false,
  logLevel: 'silent',
  plugins: [vue()],
  resolve: { alias: { '@': source } },
  build: {
    write: false,
    cssCodeSplit: false,
    modulePreload: false,
    sourcemap: false,
    rollupOptions: {
      input: entry,
      output: { format: 'iife', inlineDynamicImports: true }
    }
  }
})
// 单文件报表只接受一段独立脚本和可内联的样式。
const chunks = output.filter((part) => part.type === 'chunk')
const styles = output.filter((part) => part.type === 'asset' && part.fileName.endsWith('.css'))
if (chunks.length !== 1 || output.length !== styles.length + 1 || chunks[0].imports.length) {
  throw new Error('报表引用了无法嵌入的外部资源')
}
const css = styles.map((part) => part.source).join('\n')
if (/@import\b|url\((?!\s*['"]?(?:data:|#))/i.test(css)) {
  throw new Error('报表样式必须能够离线加载')
}

// 报表只作为 JSON 读取。转义 HTML 解析器识别的结束标记，避免数据进入脚本。
const data = JSON.stringify(report).replaceAll('<', '\\u003c')
const script = chunks[0].code.replace(/\r\n?/g, '\n').replace(/<\/script/gi, '<\\/script')
// 对最终嵌入的脚本文本计算摘要，供页面内容安全策略核对。
const hash = createHash('sha256').update(script).digest('base64')
const html = `<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'sha256-${hash}'; style-src 'unsafe-inline'; img-src data: blob:; font-src data:; base-uri 'none'; form-action 'none'">
  <title>售后分析</title>
  <style>
    *, *::before, *::after { box-sizing: border-box; }
    body { margin: 0; background: #f2f6fb; color: #1d3349; font-family: "PingFang SC", "Microsoft YaHei", "Noto Sans CJK SC", system-ui, sans-serif; }
    button, input, select, textarea { font: inherit; }
    ${css.replace(/<\/style/gi, '<\\/style')}
  </style>
</head>
<body>
  <div id="app"></div>
  <noscript>请使用支持 JavaScript 的浏览器打开此离线报表。</noscript>
  <script id="report-data" type="application/json">${data}</script>
  <script>${script}</script>
</body>
</html>`
process.stdout.write(html, 'utf8')
