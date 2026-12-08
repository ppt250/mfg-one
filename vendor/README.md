# vendor/

## cloud-sdk.js

WorkBuddy 云服务浏览器 SDK（IIFE 构建），由 `/sdk.js` 路由从本站发出。

- 来源：`https://cdn.jsdelivr.net/npm/@tencent-ai/workbuddy-cloud-sdk@dev/lib/index.global.js`
- 取回时间：2026-12-01
- 大小：71891 字节
- 全局名：`WorkBuddyCloud`

为什么要存一份在仓库里：官方给的用法是页面直接引 jsdelivr。但国内网络到 jsdelivr 时通时不通，
一旦运行时拉不到，客诉页那颗「起草」按钮就是死的，且不报错只留一句提示。存本地由 `app.py`
的 `/sdk.js` 路由发出去，运行时不再依赖第三方 CDN。

升级方式：重新下载覆盖本文件，改上面的取回时间与大小，然后确认 `app.py` 里 `AI_SCRIPT`
用到的接口（`createWorkBuddyCloud` / `llm.models.list` / `llm.chat.completions.create`）还在。

注意：这个文件里没有密钥。`publishableKey` 在 `app.py` 的 `CLOUD` 常量里，它是公开标识，
不是凭据；真正的环境凭据始终留在服务端，页面拿不到。
