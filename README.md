# A 股 Notion 信息中枢

这个项目会在 GitHub Actions 中定时抓取 A 股市场概览，并写入你的 Notion database。

当前抓取字段：

- 当日 A 股总成交额，单位为亿元
- 上涨、下跌、平盘家数
- 涨停、跌停家数
- 上证指数、深证成指、创业板指及其涨跌幅
- 自动创建或更新当天对应的 Notion 页面

数据源优先级：

1. 如果配置了 `TUSHARE_TOKEN`，优先使用 Tushare Pro。
2. 如果 Tushare 未配置、当天无数据或接口失败，自动回落到 AKShare。

## Notion 配置

先在 Notion 建一个 database，并把你的 Notion integration 邀请到这个 database。

推荐字段如下：

| 字段名 | 类型 |
| --- | --- |
| 名称 | Title |
| 日期 | Date |
| 成交额(亿元) | Number |
| 上涨家数 | Number |
| 下跌家数 | Number |
| 平盘家数 | Number |
| 涨停家数 | Number |
| 跌停家数 | Number |
| 上证指数 | Number |
| 上证涨跌幅 | Number |
| 深证成指 | Number |
| 深证涨跌幅 | Number |
| 创业板指 | Number |
| 创业板涨跌幅 | Number |
| 备注 | Text |
| 更新时间 | Date |
| 数据源 | Text |

脚本会自动读取 database schema，只更新已经存在的字段。如果你暂时只建了 `名称`、`日期`、`备注`，也能先跑起来。

## GitHub Secrets

在 GitHub 仓库里进入 `Settings` -> `Secrets and variables` -> `Actions`，添加：

- `NOTION_TOKEN`: Notion integration secret
- `NOTION_DATABASE_ID`: Notion database id
- `TUSHARE_TOKEN`: 可选；配置后优先使用 Tushare Pro

## 运行时间

GitHub Actions 默认在 A 股交易日收盘后运行：

- 北京时间周一到周五 16:30
- UTC 时间周一到周五 08:30

也可以在 Actions 页面手动运行，并填写 `target_date` 回填：

- 单日：`20260603`
- 范围：`20260601-20260604`

范围回填会自动跳过非交易日。配置了 `TUSHARE_TOKEN` 时，脚本会复用 Tushare client 和交易日历；全市场日线按交易日拉取，指数和涨跌停数据尽量批量拉取，减少不必要的重复 API 调用。

历史日期回填需要 `TUSHARE_TOKEN`。AKShare 在这个项目里只作为当天实时行情 fallback，避免把当天数据误写到历史日期。

## 本地运行

```powershell
$env:NOTION_TOKEN="secret_xxx"
$env:NOTION_DATABASE_ID="xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"
$env:TUSHARE_TOKEN="xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx"
$env:TARGET_DATE="20260601-20260604"
python src/a_share_notion_sync.py
```

## 上传到 GitHub

如果本机已经安装 git：

```powershell
git init
git add .
git commit -m "Create A-share Notion data puller"
git branch -M main
git remote add origin https://github.com/<你的用户名>/<仓库名>.git
git push -u origin main
```
