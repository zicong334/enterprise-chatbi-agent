# vendor/ —— 内置的前端运行时目录

按项目约定，此目录用于存放**内置**的前端运行时（如 `vue.global.prod.js`），
以保证完全离线可用。

## 当前内容

| 文件 | 说明 |
|---|---|
| `vue.global.prod.js` | **Vue 3.5.47** 完整版运行时（含运行时 + 模板编译器），174 KB |

## 来源

```bash
npm pack vue@3
tar -xzf vue-3.5.47.tgz
cp package/dist/vue.global.prod.js frontend/vendor/vue.global.prod.js
```

即从 npm 官方 registry 取得 `vue@3.5.47` 的 tarball，解包后复制
`package/dist/vue.global.prod.js`。文件随仓库分发，**运行时不访问任何 CDN、不发起外部请求**。

未在项目内创建 `package.json` / `node_modules`，也未做全局安装；`npm pack` 仅用于获取该文件。

## 为什么是完整版而非 runtime 版

模板直接写在 `index.html` 的 `<div id="app">` 内部，由 Vue 的运行时编译器就地编译，
因此需要带编译器的 `vue.global.prod.js`。`vue.runtime.global.prod.js`（仅运行时）
**不支持 in-DOM 模板**，不可用于本项目。

## 缺失时的降级

若本文件缺失，`app.js` 启动时检测不到 `window.Vue`，不会进入 Vue 挂载流程，
而是渲染一条红色「前端运行时缺失」提示并指明恢复方式——**页面不会白屏**。
恢复步骤见上级目录 `README.md` 的「3.2 降级与恢复」。
