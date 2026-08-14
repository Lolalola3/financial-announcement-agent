# 数据源合规记录

## 当前状态

- 主源：巨潮资讯 `www.cninfo.com.cn` / `static.cninfo.com.cn`；
- `source_contract_v1` 当前为 `live_smoke_verified`；2026-08-12 已低频验证公告发现 POST、
  首页面分页字段、深/沪/北参数、官方 PDF URL、MIME/magic/SHA-256/CAS 和原生文本解析；
  多页遍历与停止条件仅由冻结 HTTP fixture 验证；
- 2026-08-12（Asia/Shanghai）使用稳定可识别 UA 做了两次只读合规探针：
  `GET https://www.cninfo.com.cn/robots.txt` 返回 404，候选规则页
  `GET https://www.cninfo.com.cn/new/commonUrl?url=disclosure/rules` 返回 500；
- 官方主页说明平台由深圳证券信息有限公司运营并提供公开公告浏览；检索到的官方
  [APP 隐私政策](https://static.cninfo.com.cn/cninfoapp/strategy/privacy.html)说明游客可浏览公告，
  但这两项信息均不构成对自动化公告接口、批量下载或商用复用的明确授权；
- `robots.txt` 404 既不表示允许也不表示禁止；本项目按非商业面试最小样本、稳定可识别 UA、
  1 req/s、无 Cookie/身份伪装、有限重试执行。它不是商业复用授权；
- 常规 CI 仅使用明确标为 synthetic 的冻结 HTTP fixture。

## 2026-08-14 深交所第二官方源记录

- 官方公告页当前前端脚本确认 metadata endpoint 为
  `www.szse.cn/api/disc/announcement/annList`，POST JSON、1-based pagination、每页 50 条，
  `channelCode=listedNotice_disc`；fixture 冻结 `data`/`announceCount` 及数组型证券代码字段；
- 低频 LIVE smoke 发现 5 条，下载 1 条 `disc.static.szse.cn` 官方 PDF，SHA-256 为
  `730a5983bd655047c91c8513b3e5cca44b54986a575e2a27b33227b58d34baea`，2/2 页原生文本可用；
- 适配器只覆盖深圳市场，不替代巨潮三市场主源；稳定可识别 UA、TLS 校验、无 cookie、无代理或
  身份轮换，失败时按 allowlist/MIME/magic/大小/熔断规则关闭；
- 深交所法律声明允许在遵守法律与声明前提下非商业浏览、下载；商业抓取、出售或传播仍需许可。
  本次只是低频工程 smoke，不代表官方 API SLA 或商业授权；
- 脱敏技术记录见 `evals/reports/szse-source-contract-20260814.json`。

## 2026-08-14 上交所回退源记录

- 官方上市公司公告页与当前前端脚本确认 metadata endpoint 为
  `query.sse.com.cn/security/stock/queryCompanyBulletinNew.do`，GET/JSONP、1-based pagination；
- 低频 smoke 返回 HTTP 200，`result` 为每条记录一个嵌套列表，`pageHelp` 提供 total/pageCount；
  adapter 只将其作为 `shanghai_only` 回退源，不宣称覆盖深市或北市；
- 上交所法律声明允许在遵守声明和法律前提下基于非商业目的浏览、下载；商业抓取/传播仍需书面许可；
- 官方页面将相对 PDF 路径拼到 `static.sse.com.cn`。本测试环境访问该路径返回 HTTP 200 HTML，
  响应头含 `X-Tengine-Error: denied by bot`。严格下载器以 `PDF_MIME_MISMATCH` 失败关闭；未保存
  cookie、未换代理/指纹、未尝试绕过。当前仅 `fetch-sse --metadata-only --live` 可复现成功；
- 脱敏技术记录见 `evals/reports/sse-source-contract-20260814.json`。

## 2026-08-12 LIVE 记录

- 真实公告发现：12 个四类别×三市场查询，12 页，发现 360 个候选；
- 冻结 manifest：目标并选中 52 条，深/沪/北均有记录；52 条完成 PDF 校验、下载/CAS、
  SQLite 版本登记和逐页解析；另有重大合同窄化补样 13 条；合并去重后为 65 条真实候选；
- 65 条候选经标题/正文规则独立复核，查询类别匹配 41 条：分红 13、业绩预告 8、重大合同 11、
  股权变动 9；其余 24 条保留为 source candidate，不计作有效类别样本；
- 相同单条命令复跑结果为 `downloaded=false`、`cache_hit=true`、`new_version=false`；
- 真实空结果页的 `announcements` 为 JSON `null`，已冻结为等价空数组；
- 真实观察到 `category_rcjy` 比“重大合同”深类宽，现用公开全文关键词“重大合同”缩小候选，
  并继续由标题/正文规则独立验收；不把 source query label 当 gold。
- 可跟踪脱敏证据见 `evals/reports/cninfo-live-engineering-summary.json`；它只保存计数与哈希，
  不保存公告正文、Cookie 或身份信息。

## 已实现的安全边界

- 仅 HTTPS/443、精确 host allowlist、逐跳重定向复验；拒绝 userinfo、IP literal 和越界 host；
- 稳定可识别 UA，不轮换代理/指纹，不绕过登录、CAPTCHA 或签名；
- 403/429/5xx 仅有限重试、尊重 Retry-After、退避和熔断；
- PDF 校验 MIME、magic、流式大小、SHA-256 与同卷原子 CAS；
- raw provenance 只保留白名单响应头，不保存 Cookie、Authorization 或完整请求头。

## 上线前阻断项

当前验证只支持本面试项目的低频研究样本。扩大抓取频率、长期运行、对外提供数据或商业使用前，
仍需站点运营方授权与法务复核。CLI 必须显式传 `--live`，默认不会联网。
