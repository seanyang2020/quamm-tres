/**
 * 运行时公共 base（反代子路径友好）。
 *
 * vite `base: './'` 只覆盖打包产物里的 ./assets/*；
 * window.open / public/ 手写页 / WS 必须走本模块，不能手拼根路径。
 *
 * 规则（hash 路由不影响 pathname）：
 * - 以 '/' 结尾 → 原样
 * - 末段含 '.'（像文件）→ 截到父目录并补 '/'
 * - 否则视为目录（SPA 挂在 /tres201 无尾斜杠）→ 补 '/'
 *
 * 例：/tres201/ → /tres201/；/ → /；/tres201 → /tres201/；
 *     /tres201/shell.html → /tres201/
 *
 * 说明：若把「/tres201」按「文件」砍成「/」会再次丢掉子路径前缀；
 * 因此无扩展名的末段按目录处理，与线上 cpolar `/tres201/#/...` 一致。
 */

export function appBase(pathname) {
  let p = pathname == null || pathname === '' ? '/' : String(pathname)
  if (!p.startsWith('/')) p = '/' + p
  if (p.endsWith('/')) return p
  const i = p.lastIndexOf('/')
  const last = p.slice(i + 1)
  if (last.includes('.')) {
    return (p.slice(0, i + 1) || '/')
  }
  return p + '/'
}

/** 拼出站点内绝对路径（含 base 前缀）。path 可带或不带前导 '/'。 */
export function appUrl(path, pathname) {
  const base = appBase(pathname)
  const rel = String(path == null ? '' : path).replace(/^\//, '')
  return base + rel
}
