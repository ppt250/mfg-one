# deploy/ — 发布层（网关 + 统一外壳 + 快照同步）

一个进程对外只开一个地址，里面挂两套系统：根路径是 **MFG-ONE 业务驾驶舱**，
`/board` 是 **Agent 工作台看板**。两套系统各自的业务代码一行不改，全部能力做在入口层。

这些文件以前放在站点根（`C:\Users\demo\sites\unified`）却不在任何 git 仓库里——
网关是线上唯一入口，改坏了没有回滚手段（v1.0 发布就因为启动方式失败过一次）。
2026-11-27 搬进本仓库（π：「放在驾驶舱仓库不可以吗」），从此跟业务代码同版本演进。

## 本目录是发布层的唯一正本（2026-11-27 起）

修复轮里一度同时存在 `deploy/` 和 `site/` 两套网关（同一份逻辑改两遍，靠人工保持一致）。
**`site/` 已于 2026-11-27 删除，不要再建第二套。** 差异只有一行路径推导：

| 版本 | 路径根 | 假设 |
|---|---|---|
| `deploy/`（保留） | `ROOT = MFG_SITE_ROOT` 或按 `deploy → mfg → 站点根` 上推两级 | 既能被站点根启动器 `runpy` 调用，也能在本目录直接 `python serve_public.py` |
| `site/`（已删） | `HERE` = 脚本所在目录（即站点根） | 需要 `site/apply.py` 按 sha256 把文件拷到站点根，**两份必须靠人记得同步** |

`deploy/` 的 `ROOT` 写法是超集：它同时覆盖「在站点根跑」和「在仓库里跑」两种情况，
所以不需要 `apply.py` 这类拷贝步骤，也不存在「改完忘了同步」这个失败模式。

## 文件

| 文件 | 作用 |
|---|---|
| `serve_public.py` | 入口网关：口令/免登录、MFG 自动登录、Origin 自校验、`/board` 路径改写、HTML 外壳注入、`/board/ingest` 快照注入、`/__version` 版本探针 |
| `shell.py` | 统一顶栏（业务驾驶舱 / Agent 看板 / 图纸标注）、PWA manifest、手机端导航。纯字符串注入，出问题删掉调用即恢复原样 |
| `sync_board.py` | 拉两个仓库 → 生成看板快照 → 热注入；发现代码落后返回退出码 2，交给发布层重新发布 |

## 两条硬约定

**1. 站点根的 `serve_public.py` 是冻结的 6 行启动器，永远不改。**

发布平台按 `startCmd` 拉起这个路径。v1.0 发布时平台按默认入口去拉 `main.py`，
直接 `SITES_START_FAILED`，分享链接一度打不开。路径钉死比省 6 行重要得多——
启动器只做「把 deploy 目录加进 `sys.path`、把站点根通过 `MFG_SITE_ROOT` 传下去、
`runpy` 跑真正的网关」。

**2. 发布时 `startCmd` 必须显式写 `python serve_public.py`。**

不能依赖自动探测（它会去找 `main.py`）。上传前先在本地跑一遍：
`PORT=3100 python serve_public.py` → 打开 `http://127.0.0.1:3100/` 到 200 再发。

## 运行

本目录的 `serve_public.py` 可以直接跑（`ROOT` 按 `mfg/deploy → mfg → 站点根` 上推两级），
也可以由站点根启动器拉起（传 `MFG_SITE_ROOT`）：

```bash
export PORT=3100
export AB_UPSTREAM_PORT=3101
export AB_BOARD_PORT=3102
python serve_public.py
```

站点根需要有的东西：`auth.conf`（`user:pass`）、`version.json`、`mfg/`、`board/`。
免登录开关：存在 `open-access.flag` 时不校验口令（内部使用）；没有该文件时必须有
`auth.conf`，否则进程直接退出，绝不以无口令方式上线。

## 已知边界

- 平台反向代理会剥掉 `Authorization` 头、把请求头名全转小写、消费 `sharecode` 转 Cookie，
  所以鉴权同时保留 Basic、Cookie、`?k=` 三条通道，Origin 校验在入口层自校验后再剥离。
- 只注入 HTML，不改子系统的 JS 与接口；`/board` 的 `fetch("/api")` 在注入时改写成
  `/board/api`，是唯一一处字符串级改写。
- 图纸标注站（`bubble-replica`）走外链：它是 92MB 实验工作区且依赖外部识别 API，
  搬进发布包会污染产物，待整理后再内嵌。
- `board/` 仍是独立仓库（有自动快照提交），本仓库不嵌套它。
