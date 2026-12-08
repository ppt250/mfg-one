"""统一外壳：给 MFG-ONE 与 Agent 看板套同一层顶栏与移动端导航。

为什么在入口层做、不去改两个系统本身：
  mfg 的 layout() 把导航写死在 app.py 里，动它等于动业务代码（DESIGN.md 的 DX/AX
  红线：改界面不许动契约）。外壳只做纯注入，mfg / board 一行不改；注入出问题时
  把 SHELL_ENABLED 关掉即恢复原样，不留半改状态。

注入位置固定在 </body> 前：顶栏是 position:fixed，不参与 mfg 的 body grid 布局，
不会把 nav / main 挤到第二行。
"""
import html
import json
import urllib.parse

# 同一域名下的系统 + 已独立在线的系统。外链直接写完整 URL（自带 sharecode），
# 不再拼当前站的 sharecode，否则会被对方网关判为无效。
DRAWING_URL = ("https://example-bubble.app.example.com"
               "/?sharecode=<YOUR_SHARECODE>")
SYSTEMS = (
    ("/", "mfg", "业务驾驶舱"),
    ("/board", "board", "Agent 看板"),
    (DRAWING_URL, "drawing", "图纸标注"),
)

CSS = """
.mx-top{position:fixed;top:0;left:0;right:0;height:44px;display:flex;align-items:center;gap:1px;
padding:0 12px;background:#fff;border-bottom:1px solid #e7e9ef;z-index:2147483000;
font:13px/1.2 "Microsoft YaHei","PingFang SC",system-ui,-apple-system,sans-serif;color:#14161c}
.mx-top .mx-brand{display:flex;align-items:center;gap:7px;font-weight:600;padding:0 8px 0 2px;
color:#14161c;text-decoration:none;white-space:nowrap;font-size:13px}
.mx-top .mx-brand i{width:17px;height:17px;border-radius:5px;background:linear-gradient(135deg,#5b6ae0,#8b5cf6);display:block}
.mx-top .mx-sep{width:1px;height:16px;background:#e7e9ef;margin:0 7px}
.mx-top .mx-tab{padding:5px 10px;border-radius:7px;color:#6b7180;text-decoration:none;white-space:nowrap}
.mx-top .mx-tab:hover{background:#f4f5f9;color:#14161c;text-decoration:none}
.mx-top .mx-tab[aria-current="true"]{background:#eef0fc;color:#4f5bd5;font-weight:600}
body{padding-top:44px}
nav[aria-label="模块"]{height:calc(100vh - 44px);top:44px}
@media(max-width:900px){
  nav[aria-label="模块"]{height:auto;min-height:0;top:44px}
  .mx-top{padding:0 10px;gap:0}
  .mx-top .mx-brand span{display:none}
  .mx-top .mx-tab{padding:5px 8px;font-size:12px}
  .table table{min-width:34rem}
}
"""

PWA = (
    '<meta name="theme-color" content="#ffffff">'
    '<meta name="apple-mobile-web-app-capable" content="yes">'
    '<meta name="apple-mobile-web-app-status-bar-style" content="default">'
    '<link rel="manifest" href="/manifest.webmanifest{q}">'
    '<link rel="apple-touch-icon" href="/icons/app.svg">'
)

ICON = (
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 512 512">'
    '<rect width="512" height="512" rx="112" fill="#5E6AD2"/>'
    '<path d="M136 352V176l60-16 60 96 60-96 60 16v176h-56V252l-52 82h-24l-52-82v100z"'
    ' fill="#fff"/></svg>'
)


def _q(sharecode):
    return f"?sharecode={urllib.parse.quote(sharecode)}" if sharecode else ""


def topbar(current, sharecode):
    q = _q(sharecode)

    def href_of(href):
        return href if href.startswith("http") else href + q

    tabs = "".join(
        f'<a class="mx-tab" href="{html.escape(href_of(href))}"'
        f'{" target=_blank rel=noopener" if href.startswith("http") else ""} '
        f'aria-current="{"true" if key == current else "false"}">{html.escape(label)}</a>'
        for href, key, label in SYSTEMS
    )
    return (
        '<div class="mx-top" role="navigation" aria-label="系统切换">'
        f'<a class="mx-brand" href="/{q}"><i></i><span>工作台</span></a><span class="mx-sep"></span>'
        f"{tabs}</div>"
    )


def manifest(sharecode):
    start = "/" + _q(sharecode)
    return json.dumps({
        "name": "MFG-ONE 制造业一体化",
        "short_name": "MFG-ONE",
        "start_url": start,
        "scope": "/",
        "display": "standalone",
        "background_color": "#ffffff",
        "theme_color": "#ffffff",
        "icons": [{"src": "/icons/app.svg", "sizes": "any", "type": "image/svg+xml"}],
    }, ensure_ascii=False).encode()


def inject(data, current, sharecode):
    """把顶栏与 PWA 声明注入一段 HTML 响应。非 HTML 原样返回调用方自己判断。"""
    css = f"<style>{CSS}</style>".encode()
    pwa = PWA.format(q=_q(sharecode)).encode()
    bar = topbar(current, sharecode).encode()

    if b"</head>" in data:
        data = data.replace(b"</head>", css + pwa + b"</head>", 1)
    else:
        data = css + pwa + data

    if b"</body>" in data:
        data = data.replace(b"</body>", bar + b"</body>", 1)
    else:
        data = data + bar
    return data
