"""Chinese -> English display translation shared by the dashboard, the run log page, onsite mails and the Excel report.

Pages are generated in Chinese (the stored check messages are Chinese too); the 中文 / English switch translates the
rendered text in the browser with these tables, so old database records are translated the same way as new ones.
translate() applies the same tables in Python for mails and the English Excel copy.

Order: PATTERNS (regex, '$1' style groups) first, then PHRASES (longest first), then punctuation.
Pattern sources must work in both Python and JavaScript regex engines.
"""
import json
import re

CJK = re.compile(r"[\u3000-\u303f\u4e00-\u9fff\uff00-\uffef]")

C, O, P, S, E = "[，,]", "[（(]", "[）)]", "[：:]", "[。.]"
_DATE = r"(\d{4}-\d\d-\d\d)"
_DT = r"(\d{2,4}-\d\d(?:-\d\d)? \d\d:\d\d)"

PATTERNS: list[tuple[str, str]] = [
    # SharePoint archive sync
    (r"本次同步 (\d+) 个文件", "$1 files synced this run"),
    (r"SharePoint 和服务器还有 (\d+) 个文件不一致", "$1 files still differ between SharePoint and the server"),
    (r"SharePoint 上 (\d+) 项检查没通过", "$1 checks fail on SharePoint"),
    (r"SharePoint 上多出 (\d+) 个服务器没有的文件", "SharePoint has $1 files that are not on the server"),
    (r"SharePoint 上的 (.+?)：", "On SharePoint, $1: "),
    # NI website / certificates
    (rf"网站上的校准日期是 (\S+?){C} ?证书是 (\S+?){C} ?新证书还没上传", "website shows cal date $1, certificate is $2 – new certificate not uploaded yet"),
    (rf"网站查不到这个 SN{O}证书日期 (\S+?){P}", "SN not found on the website (certificate date $1)"),
    (rf"(\d+) 张证书已核对[；;] ?其中 (\d+) 张缺 Cal Date{C} ?仅核对 SN", "$1 certificates checked; $2 have no Cal Date, SN checked only"),
    (rf"{O}(\d+) 张缺 Cal Date{C} ?仅核对 SN{P}", " ($1 without Cal Date, SN checked only)"),
    (r"(\d+) 张证书的 SN 和日期都和 NI 网站一致", "SN and date of all $1 certificates match the NI website"),
    (rf"(\d+) 张证书在 NI 网站上没有对上{O}SN \+ 校准日期{P}", "$1 certificate(s) do not match the NI website (SN + cal date)"),
    (rf"{O}(\d+) 台 fail 不上传{C} ?未核对{S} ?", " ($1 failed units not uploaded, not checked: "),
    (rf"NI 网站暂时查不了{O}(.+?){P}{C} ?(\d+) 张证书未核对", "NI website unavailable ($1), $2 certificates not checked"),
    (r"NI 网站返回 (\d+)", "NI website returned $1"),
    # form revisions
    (rf"用的是 Rev (\S+?){C} ?任务开始时{O}(\S+?){P} ?应使用 Rev (\S+?) ?{O}(\S+?) 生效{P}",
     "uses Rev $1, but Rev $3 (effective $4) applied when the job started ($2)"),
    (rf"{O}Global 现为 Rev (\S+?){C} ?是任务开始后才更新的{P}", " (Global is now Rev $1, updated after the job started)"),
    (r"Global 里读不到 (\S+) 模板的修订记录", "cannot read the revision history of the $1 template in Global"),
    (r"(\d+) 个 (\S+) 文件版本有问题", "$1 $2 files have a revision problem"),
    (rf"打不开{O}(.+){P}", "cannot open ($1)"),
    # onsite close-out messages
    (rf"证书在{C} ?文件名是 (\S+?) ?{O}(.+?){C} ?字母 O/I 与数字 0/1 混淆{P}{E} ?改正 DUT 清单的 SN 即可{S} ?",
     "the certificate exists as $1 ($2, letter O/I mixed up with digit 0/1). Correct the SN in the DUT list: "),
    (r"第(\d+)位 (\S)→(\S)", "char $1 $2→$3"),
    (rf"证书放错位置{S} ?在 (.+?){C} ?没有放进 05 Cal cert", "certificate misfiled: it is in $1, not in 05 Cal cert"),
    (rf"没有完全匹配[；;] ?最接近的是 (\S+?) ?{O}(.+?){P}{C} ?请核对 SN 是否抄错", "no exact match; closest is $1 ($2) – check the SN for typos"),
    (rf"{O}排班计划 (\d+) 台{C} ?实际以 DUT 清单为准{P}", " (schedule planned $1 units; the DUT list is what counts)"),
    (rf"另有 (\d+) 个证书的 SN 不在 DUT 清单里{S} ?", "$1 more certificates have SNs that are not in the DUT list: "),
    (r"——DUT 清单可能没更新或填错", " – the DUT list may be outdated or wrong"),
    (r"PASS 板卡缺证书 (\d+) 台", "$1 PASS boards without certificate"),
    (rf"{O}另 (\d+) 台 fail 不出证书{P}", " (plus $1 failed units, no certificate by design)"),
    (r"(\d+) 台 fail 不出证书", "$1 failed units get no certificate"),
    (r"SharePoint 比服务器少 (\d+) 个 PDF 证书", "SharePoint has $1 fewer PDF certificates than the server"),
    (rf"{O}另有 (\d+) 个非 PDF 文件未归档{C} ?不要求{P}", " (plus $1 non-PDF files not archived – not required)"),
    (r"服务器上没有 OSS-(\d+) 文件夹", "no OSS-$1 folder on the server"),
    (r"只有 (\d+) 个文件", "only $1 files"),
    (r"需要 before / during / after (\d+) 份标准核查记录", "needs $1 standard verification records (before / during / after)"),
    (r"至少 (\d+) 份", "at least $1"),
    (r"^差 (\d+)$", "$1 missing"),
    (r"SN (\S+?)((?: \(.*?\))?) 在 SLA 里没有 Onsite SO", "SN $1$2 has no Onsite SO in the SLA"),
    # Qing SO note and card
    (rf"已检查 (\d+) 个唯一 SN{C} ?其中 (\d+) 个找到 Onsite SO{C} ?(\d+) 个未找到{C} ?(\d+) 项未能核实",
     "Checked $1 unique SNs: $2 have an Onsite SO, $3 not found, $4 could not be verified"),
    (r"(\d+) 个 SN 已查", "$1 SNs checked"), (r"(\d+) 个有 Onsite SO", "$1 have an Onsite SO"), (r"(\d+) 项未核实", "$1 unverified"),
    (rf"检查时间{S} ?{_DT}{E}", "Checked $1. "),
    (rf"{_DT} 查询{S} ?没有未关闭的 onsite SO{E}?", "Queried $1: no open onsite SO."),
    (rf"{_DT} 查询", "queried $1"),
    # dashboard headline, cards, notes
    (r"今天有 (\d+) 台设备需要立即处理", "$1 devices need action today"),
    (r"(\d+) 台该送未送", "$1 due but not sent"),
    (r"(\d+) 台送出后超期未回", "$1 sent and overdue for return"),
    (r"(\d+) 条客户板卡任务已逾期", "$1 customer board tasks overdue"),
    (rf"(\d+) 台设备即将到期{C} ?先锁定档期", "$1 devices due soon – book slots first"),
    (r"(\d+) 台临期", "$1 due soon"),
    (r"(\d+) 个 Matrix 类别停机", "$1 Matrix categories down"),
    (r"(\d+) 条客户板卡任务", "$1 customer board tasks"),
    (r"(\d+) 个现场任务收尾有缺漏", "$1 onsite jobs with close-out gaps"),
    (r"共 (\d+) 台在管设备", "$1 managed devices"),
    (r"国内 ?(\d+) ?天 · 海外 ?(\d+) ?天内", "domestic $1 days · overseas $2 days"),
    (r"国内(\d+)天/海外(\d+)天", "domestic $1 d / overseas $2 d"),
    (rf"(\d+) 个停机窗口已过期{C} ?待确认", "$1 downtime windows expired, to be confirmed"),
    (r"另有 (\d+) 个部分停机", "plus $1 partially down"),
    (rf"还有 (\d+) 台匹配{C} ?请输入更完整的 ID", "$1 more matches – type a more complete ID"),
    (r"(\d+) 天算在其他 OSS", "$1 days counted under another OSS"),
    (r"(\d+) 天 · (\d+) 个 OSS", "$1 days · $2 OSS"),
    (r"近 (\d+) 天 (\d+) 处", "$2 in the last $1 days"),
    (r"(\d+) 处影响补贴", "$1 affect the allowance"),
    (r"未来 (\d+) 天送校排期", "Calibration schedule, next $1 days"),
    (r"(\d+) 天送校排期", "$1-day calibration schedule"),
    (rf"数据体检{S} ?(\d+) 项待修正", "Data check: $1 items to fix"),
    (r"日期格式异常 (\d+) 处", "$1 malformed dates"),
    (r"缺设备 ID (\d+) 条", "$1 rows without device ID"),
    (r"重复 ID (\d+) 个", "$1 duplicate IDs"),
    (r"缺到期日 (\d+) 条", "$1 without due date"),
    (r"送校日期在未来 (\d+) 条", "$1 with a send date in the future"),
    (r"Active 栏为空 (\d+) 条", "$1 with an empty Active column"),
    (r"备注写了停用但 Active 栏仍是 Active (\d+) 条", "$1 noted as deactivated but still Active"),
    (rf"送校日期早于上次校准{O}已返回[、,] ?Send Date 未清空{C} ?按未送出处理{P} ?(\d+) 条",
     "$1 with a send date before the last calibration (returned, Send Date not cleared – treated as not sent)"),
    (r"(\d+) 条未填日期", "$1 without dates"),
    (r"(\d+) 个提醒", "$1 attention"), (r"(\d+) 个缺漏", "$1 gaps"), (r"(\d+) 个通过", "$1 passed"), (r"(\d+) 个准备中", "$1 pending"),
    (r"(\d+) 个 SO", "$1 SOs"),
    (r"逾期 (-?\d+) 天", "$1 days overdue"), (r"剩 (-?\d+) 天", "$1 days left"), (r"逾期 (\d+)", "$1 overdue"),
    (r"(\d\d-\d\d) 起检查", "checks start $1"),
    (r"从 (\d{4}-\d\d-\d\d \d\d:\d\d) 开始存档 01 CSC Cal Onsite record", "Archived 01 CSC Cal Onsite record since $1"),
    # run log
    (r"(\d+)分(\d+)秒", "$1m $2s"), (r"(\d+)秒", "$1s"),
    (rf"查看完整日志{O}(\d+) 行{P}", "Full log ($1 lines)"),
    (r"查看 (\d+) 条明细", "Show $1 details"), (r"查看 (\d+) 条详情", "Show $1 details"),
    (r"(\d\d:\d\d:\d\d) 检查", "checked $1"),
    (rf"未解决 (\d+) 个{O}(\d+) 个任务{P}", "$1 open ($2 jobs)"),
    (r"问题 新增 (\d+) / 解决 (\d+) / 未解决 (\d+)", "issues: $1 new / $2 resolved / $3 open"),
    (rf"结果异常{S} ?(\d+) 个问题在下一次检查全部消失{C} ?疑似服务器或网络短暂不可达{C} ?未计入问题记录",
     "Abnormal result: all $1 issues were gone at the next check – the server or network was probably briefly unreachable; not counted"),
    (rf"首次有记录的检查{S} ?当时已有 (\d+) 个问题{C} ?不算本次新增{E}?", "First recorded check: $1 issues already existed, not counted as new."),
    (rf"当时其余未解决的问题{O}(\d+){P}", "Other open issues at the time ($1)"),
    (r"(\d+)/(\d+) 步成功", "$1/$2 steps OK"),
    (r"刷新 (\d+) 次", "$1 refreshes"), (r"成功 (\d+)", "$1 OK"), (r"失败或中断 (\d+)", "$1 failed or cut off"),
    (r"邮件已发送 (\d+) 封", "$1 mails sent"), (r"当前未解决问题 (\d+) 个", "$1 open issues"),
    (r"过去 (\d+) 天", "Past $1 days"), (r"共发过 (\d+) 次", "sent $1 times"),
    (rf"草稿 {_DT} 已生成{C} ?还没发出", "draft created $1, not sent yet"),
    (rf"草稿 {_DT} 生成", "draft created $1"),
    (rf"邮件草稿未发出{O}收件人 (.+?){P}", "Mail draft not sent (to $1)"),
    (rf"问题明细{O}(.+?) 期间存在过的 (\d+) 个{P}", "Issue details ($2 open at some point in $1)"),
    (rf"记录从 {_DATE} 开始", "Records start $1"),
    (r"单独运行(.+?)检查", "$1 check run on its own"),
    (rf"生成于 {_DT}", "generated $1"),
    (rf"最近一次刷新 {_DT}", "last refresh $1"),
    (rf"看板生成{S} ?{_DT}", "Generated: $1"),
    # mail
    (rf"的现场收尾核查还有以下问题{C} ?请按下表补充或更改{C} ?完成后回复我{C} ?谢谢！?", ": the onsite close-out check still has the issues below. Please add or correct them as listed and reply to me when done. Thank you!"),
    (rf"此邮件由 CSC 校准看板生成{O}(.+?){P}", "This mail was generated by the CSC calibration dashboard ($1)"),
    (rf"看板里没有 OSS-(\d+) 的核查结果{C} ?请先刷新数据", "The dashboard has no check result for OSS-$1; refresh the data first"),
    (r"OSS-(\d+) 目前没有需要更改的问题", "OSS-$1 has nothing to correct right now"),
    (rf"排班里的 (.+?) 没有对应邮箱{C} ?请在草稿里手动填写收件人", "No mail address for $1 in the schedule; fill in the recipient in the draft"),
    (r"\[现场收尾\] (.+) 需要补充/更改 \[", "[Onsite close-out] $1 needs additions/corrections ["),
    # generic units (last)
    (r"(\d+) 周", "$1 weeks"),
    (r"(\d+) 台", "$1 units"),
    (r"(\d+) 个文件", "$1 files"),
    (r"(\d+) 个任务", "$1 jobs"),
    (r"(\d+) ?个", "$1"),
    (r"(\d+) 条", "$1"),
    (r"(\d+) 天", "$1 days"),
    (r"(\d+) 处", "$1"),
]

PHRASES: dict[str, str] = {
    "月度工作量": "Monthly workload",
    "现场按已完成排期记录的完成日期统计；一条记录计一个项目。缺少、无效或未来的完成日期不计入月度统计，单独列出。":
        "Onsite totals use the completion date of completed schedule records; each row is one project. Missing, invalid or future dates are listed separately.",
    "人员筛选显示该人员参与的整个项目；多人项目的数量没有分摊，不能将各人员结果相加。Inlab 已完成数据源尚待确认。":
        "A person filter shows whole projects they participated in; shared quantities are not allocated and person totals must not be added together. The Inlab completion source is not confirmed.",
    "统计使用各财年最新成功导入的记录；源表修改会影响历史月份，尚未锁定月结快照。":
        "Totals use the latest successful import per fiscal year; source changes can alter past months. Monthly snapshots are not locked.",
    "现场实际数量来自收尾检查的 DUT 清单，按 Pass 和 Fail 行数统计；共享清单在同月只计一次，未确认状态或无法归月的数量需核对。":
        "Actual onsite quantity counts Pass and Fail rows in the checked DUT list. A shared list is counted once per month; unconfirmed statuses and unallocatable quantities require review.",
    "现场实际数量": "Actual onsite quantity", "排期 Total Qty（已填）": "Scheduled Total Qty (known)",
    "排期 Total Qty": "Scheduled Total Qty", "实际数量待核对": "Actual quantities to review",
    "数量说明": "Quantity note", "待核对": "to review", "DUT 数量不可用": "DUT quantity unavailable",
    "无法按月分配": "Cannot allocate to month", "存在其他状态": "Other statuses need review",
    "共享清单，同月计一次": "Shared list; counted once per month", "已核对": "Checked",
    "Inlab 按 Dock 日期统计已采集的接收任务，不代表已完成；历史覆盖不完整。人员筛选仅适用于现场。":
        "Inlab counts observed received tasks by Dock date, not completed calibrations; historical coverage is incomplete. The person filter applies only to onsite.",
    "Inlab 状态为最后采集状态；不在最新待办不代表已完成。TAT 按最后出现日期计算，DTG 和预计到期日基于数据记录时间。":
        "Inlab status is the last observed status; absence from the latest backlog does not mean completed. TAT is measured at last seen; DTG and estimated due use the recorded observation time.",
    "Inlab 已采集范围": "Inlab observation coverage",
    "不代表完整历史。": "Historical coverage is incomplete.",
    "Inlab 接收数据不可用或尚未导入。": "Inlab received-task data is unavailable or not imported.",
    "Inlab 接收任务": "Inlab received tasks", "按 Dock 日期": "By Dock date",
    "Inlab 接收任务明细": "Inlab received-task details",
    "Inlab Dock 日期待确认（所有月份）": "Inlab Dock dates to review (all months)",
    "最后采集状态": "Last observed status", "TAT（最后出现时）": "TAT (at last seen)",
    "DTG（采集时）": "DTG (at observation)", "预计到期": "Estimated due",
    "数据记录时间": "Value observed at", "最后出现": "Last seen", "最新待办": "Latest backlog",
    "日期核对": "Date review", "仍在最新待办": "Present", "未出现，完成状态未知": "Not present; completion unknown",
    "缺 Dock 日期": "Missing Dock date", "Dock 日期在未来": "Future Dock date",
    "所选月份没有已采集的接收任务。": "No observed received tasks for the selected month.",
    "下载 Excel（所有月份和人员）": "Download Excel (all months and people)",
    "Excel 导出暂不可用，请关闭 Excel 后刷新。": "Excel export is unavailable; close Excel and refresh.",
    "数据范围": "Data coverage",
    "仅包含已导入财年，不代表其他财年为零。": "Only imported fiscal years are included; other years are not necessarily zero.",
    "现场数据不可用或尚未导入，无法计算工作量。": "Onsite data is unavailable or not imported; workload cannot be calculated.",
    "现场数据不可用或尚未导入。": "Onsite data is unavailable or not imported.",
    "全部月份": "All months", "全部人员": "All people",
    "现场项目": "Onsite projects", "型号数量（已填）": "Model quantity (known)",
    "Total Qty（已填）": "Total Qty (known)", "数量待核对": "Quantity to review",
    "Inlab 已完成": "Inlab completed", "数据源待确认": "Source to be confirmed",
    "现场已完成明细": "Completed onsite details", "完成日期待确认（所有月份）": "Completion date to review (all months)",
    "型号明细": "Model details", "型号合计": "Model total",
    "数量核对": "Quantity review", "原始日期": "Original date",
    "缺完成日期": "Missing completion date", "完成日期格式异常": "Invalid completion date",
    "完成日期在未来": "Future completion date", "数量未填或格式异常": "Quantity missing or invalid",
    "两种数量不一致": "Totals do not match",
    "缺失": "missing",
    "所选月份没有已完成记录。": "No completed records for the selected month.",
    "没有待确认的日期。": "No dates need review.",
    "安全 KPI": "Safety KPI",
    "未完成": "Incomplete",
    "需要跟进的任务": "Tasks needing follow-up",
    "Cority 已完成的任务": "Completed tasks in Cority",
    "上次成功同步": "Last successful sync",
    "最近同步失败，数据可能过期": "Latest sync failed; data may be stale",
    "最近同步失败，请登录后重试": "Latest sync failed; sign in and retry",
    "尚未同步，请登录 Cority": "Not synced; sign in to Cority",
    "尚无 Cority 数据，请刷新并完成登录。": "No Cority data; refresh and complete sign-in.",
    "安全：未完成任务": "Safety: incomplete tasks",
    "安全：已完成任务": "Safety: completed tasks",
    "任务内容": "Task details",
    # explanatory paragraphs (whole clauses, original punctuation)
    "按 onsite checklist 逐项核对": "Checked item by item per the onsite checklist",
    "证书 SN 和校准日期能在 sine.ni.com 查到": "certificate SN and cal date can be found on sine.ni.com",
    "表单版本按 Global 模板的修订记录核对：只有任务开始时新版已生效、却还在用旧版才提醒。":
        "Form revisions are checked against the Global template revision history: flagged only when a newer revision was already in effect when the job started but the old one was used. ",
    "结束 5 天后仍缺的才提醒，之前算准备中；fail 的板卡不出证书，不算缺。":
        "Missing items are flagged 5 days after the job ends, before that the job is pending; failed boards get no certificate and are not counted as missing. ",
    "点状态或步骤会复制文件夹路径，Win+R 粘贴回车即可打开。":
        "Click a status or step to copy the folder path, then paste it into Win+R and press Enter to open it.",
    "从当前 FY 排班中筛选 Qing 负责的 OSS，读取 02 DUT 清单 SN；":
        "Takes the OSS jobs Qing owns in the current FY schedule and reads the SNs from their 02 DUT lists; ",
    "在 SLA_2026.xlsx 的 Raw data_without formulas 表中，只有 Service Type 包含 Onsite 且 SO Number 非空才算已创 SO。":
        "in the Raw data_without formulas sheet of SLA_2026.xlsx an SO only counts when Service Type contains Onsite and SO Number is filled. ",
    "已完成和进行中的现场任务，按开始到结束的自然日计算（含周末，进行中的算到今天），扣除法定节假日（调休的休息日不扣）；":
        "Completed and in-progress onsite jobs, counted in calendar days from start to end (weekends included, in-progress jobs up to today), minus statutory holidays (swapped rest days are not deducted); ",
    "同一个人同一天在两个 OSS 里只算一次，算在后开始的 OSS。选一个人查看他每个 OSS 的补贴天数。":
        "a person's day in two OSS jobs counts once, for the later-starting OSS. Pick a person to see their allowance days per OSS.",
    "每次刷新都和上一次的内容对比，列出改过的字段（插入行、行号变化不算改动）。":
        "Every refresh is compared with the previous one and changed fields are listed (inserted rows and row-number shifts are not changes). ",
    "这里只能看出改了什么、在哪次刷新时发现；要知道是谁改的，请在 Excel 里打开“版本历史”。":
        "This shows what changed and at which refresh it was found; to see who changed it, open \"Version history\" in Excel. ",
    "表示已完成或进行中任务的人员、日期被改，会影响出差补贴。":
        " means people or dates of a completed or in-progress job changed, which affects the travel allowance.",
    "列表为空表示所有 onsite SO 都已关闭。": "An empty list means all onsite SOs are closed. ",
    "每个问题 = 一个任务的一个检查项（或 Qing 的一个缺 Onsite SO 的 SN）。":
        "One issue = one check item of one job (or one of Qing's SNs without an Onsite SO). ",
    "第一次检查出来算\"发现\"，之后某次检查不再出现算\"解决\"。": "It is \"found\" at the first check that shows it and \"resolved\" at the first later check that no longer does. ",
    "疑似服务器/网络异常导致的整批误报不计入。": "Batches of false alarms caused by server/network glitches are not counted.",
    "正在生成 Outlook 草稿（约 10 秒）。检查后点发送；发出后会自动记录，刷新本页即可看到。首次使用需先运行":
        "Creating the Outlook draft (about 10 seconds). Check it and click Send; it is recorded automatically and shows after a page refresh. First time: run",
    "Win+R 或资源管理器地址栏粘贴，回车打开": "paste into Win+R or the Explorer address bar and press Enter",
    "Standards List 里没有这个 ID、SN 或型号": "Standards List has no such ID, SN or model",
    "05 Cal cert 里没有 NI 格式（客户名_SN_日期）或 MP300 格式（SN - 编号_Certificate）的证书，不查网站":
        "05 Cal cert has no NI-format (customer_SN_date) or MP300-format (SN - serial_Certificate) certificates; website not checked",
    "05 Cal cert 里没有相近的文件名，证书可能还没出或没上传": "05 Cal cert has no similar file name – the certificate may not be issued or uploaded yet",
    "Records Management 里还没有这个 OSS 文件夹": "Records Management has no folder for this OSS yet",
    "没有 Failure Report，不需要检查": "no Failure Report, nothing to check",
    "没有找到 Revision History 版本号": "no Revision History revision found",
    "不再检查（任务已移出排班或跨财年）": "no longer checked (job removed from the schedule or new fiscal year)",
    "排班表没有填写 OSS 编号": "no OSS number in the schedule",
    "Qing 的现场排班没有 OSS 编号": "Qing's onsite schedule row has no OSS number",
    "没有对应的 DUT 清单检查缓存": "no cached DUT list check for this job",
    "DUT 清单中没有可核对的 SN": "no SN to check in the DUT list",
    "DUT 清单没有 Cal Date": "the DUT list has no Cal Date",
    "本次运行跳过了 NI 网站核对": "NI website check skipped in this run",
    "NI 网站没有通过 Cloudflare 验证": "NI website did not pass the Cloudflare check",
    "前面步骤出错，保留上一版看板": "an earlier step failed; previous dashboard kept",
    "进程被终止（窗口被关闭或注销）": "process terminated (window closed or user signed out)",
    "进程被中断（Ctrl+C）": "process interrupted (Ctrl+C)",
    "未启动：已有刷新在运行": "not started: another refresh was running",
    "未完成（中途中断）": "incomplete (cut off)",
    "（按时间推断）": " (inferred from time)",
    "关闭了草稿或还没发送": "draft closed or not sent yet",
    "生成 Outlook 草稿：问题明细 + 卡片截图，抄送我": "Create an Outlook draft: issue details + card screenshot, cc me",
    "发送后问题有变化": "issues changed since sending",
    "刷新结果与当前看板不一致": "Refresh result does not match this dashboard",
    "请手动刷新或检查日志": "reload the page or check the log",
    "尚无完整刷新结果": "No complete refresh yet",
    "请参考各来源入库时间": "see the load time of each source",
    "当前数据可能过期": "data may be outdated",
    "当前显示上次数据": "showing the previous data",
    "当前显示已生成数据": "showing the generated data",
    "未检测到刷新启动": "Refresh did not start",
    "刷新状态未确认": "Refresh status not confirmed",
    "刷新状态未知": "Refresh status unknown",
    "请检查运行日志": "check the run log",
    "正在启动刷新": "Starting refresh",
    "刷新未完成": "Refresh incomplete",
    "正在刷新": "Refreshing",
    "最近刷新完成": "Last refresh completed",
    "部分刷新": "Partial refresh",
    "未重新采集 APEX": "APEX not re-fetched",
    "最近入库（文件未变可能较早）": "Last loaded (may be older when the file did not change)",
    "查找仪表：输入设备 ID、SN 或型号（按 / 聚焦）": "Find a device: type a device ID, SN or model (press / to focus)",
    "按设备 ID 查找仪表": "Find a device by ID",
    "搜索 SN、设备 ID、客户、vendor": "Search SN, device ID, customer, vendor",
    "搜索 OSS、客户、负责人、检查项、错误": "Search OSS, customer, owner, check item, error",
    "搜索客户、OSS、负责人、检查项": "Search customer, OSS, owner, check item",
    "出差补贴：按员工查看每个 OSS 的天数": "Travel allowance: days per OSS for each person",
    "还没有检查结果。运行 scripts/check_onsite.py 生成。": "No check results yet. Run scripts/check_onsite.py.",
    "没有发现漏创 Onsite SO 的 SN。": "No SN without an Onsite SO.",
    "以下排班无法核实，不计入漏创数量：": "These schedule rows could not be verified and are not counted:",
    "没有已完成或进行中的现场任务。": "No completed or in-progress onsite jobs.",
    "还没有发现改动。": "No changes found yet.",
    "还没有抓取过。运行 scripts/collect_onsite_so.py --fetch。": "Not fetched yet. Run scripts/collect_onsite_so.py --fetch.",
    "未来没有需要送校的设备。": "No devices due for calibration.",
    "没有需要处理的项目。": "Nothing to handle.",
    "暂无已排日期的任务": "No scheduled jobs",
    "当前没有 Qing 的现场记录": "No onsite records for Qing",
    "等待成功完成一次检查": "waiting for a successful check",
    "今天没有紧急事项": "Nothing urgent today",
    "过去一年没有记录。": "No records in the past year.",
    "没有符合条件的记录。": "No matching records.",
    "这个月没有问题记录": "No issues this month",
    "需要补充 / 更改的内容": "What to add / correct",
    "看板截图": "Dashboard screenshot",
    "服务器文件夹": "Server folder",
    "生成邮件失败": "Could not create the mail",
    "链接里没有 OSS 编号": "No OSS number in the link",
    "CSC 现场收尾邮件": "CSC onsite close-out mail",
    "数据源尚不可用": "data source not available yet",
    "检查异常": "check error",
    # sections, cards, labels
    "CSC 校准看板": "CSC Calibration Dashboard",
    "运行日志": "Run log", "运行记录": "Runs", "问题记录": "Issues", "月度分析": "monthly analysis",
    "← 返回看板": "← Back to dashboard", "返回看板": "Back to dashboard",
    "刷新数据": "Refresh data", "复制摘要": "Copy summary", "已复制": "Copied",
    "设备维护": "Equipment", "现场校准": "Onsite calibration", "实验室校准": "Lab calibration",
    "明细": "Details", "导出 CSV（Excel）": "Export CSV (Excel)", "导出 CSV": "Export CSV",
    "显示全部列": "Show all columns", "收起次要列": "Hide extra columns", "显示全部": "Show all",
    "内部设备待办": "Internal device to-dos", "客户板卡任务": "Customer board tasks", "现场校准排班": "Onsite calibration schedule",
    "现场收尾检查": "Onsite close-out check", "收尾检查": "Close-out check", "Qing 漏创 Onsite SO": "Qing: missing Onsite SO",
    "未关 Onsite SO": "Open Onsite SO", "出差补贴": "Travel allowance", "排班变更记录": "Schedule change log", "排班变更": "Schedule changes",
    "Matrix 停机": "Matrix down", "数据体检": "Data check", "送校排期": "calibration schedule",
    "立即送检": "Send now", "过期且未送出": "Expired and not sent", "已送出，催 vendor": "Sent, chase vendor", "超期未回": "Overdue for return",
    "临期": "Due soon", "已送出，未到期": "Sent, not due", "在途": "In transit", "在途跟踪": "Track in transit",
    "立即送检 · 联系 vendor": "Send now · contact vendor", "催办 vendor · 超期未返回": "Chase vendor · overdue for return",
    "锁定档期 + 报关准备": "Book slot + customs prep", "锁定档期": "Book slot",
    "下一个": "Next", "正在进行": "In progress", "进行中": "In progress", "已完成": "Completed", "已确认排期": "Confirmed",
    "待排期": "To schedule", "潜在需求": "Potential", "板卡未填": "boards not filled in",
    "全部通过": "All passed", "准备中": "Pending", "有缺漏": "Gaps", "需要留意": "Attention",
    "全部已关闭": "all closed", "下次刷新": "next refresh",
    "已停用": "Deactivated", "状态未填": "status not filled in", "缺到期日": "no due date", "正常": "OK",
    "日期异常": "bad date", "未填": "not filled", "预警": "warning", "未记录": "not recorded", "（有错误）": " (with errors)",
    "未查": "not checked", "尚未运行": "not run yet", "OSS 未填": "OSS not filled",
    "上次校准": "Last cal", "型号": "Model", "描述": "Description", "类型": "Type", "到期": "Due", "周期(月)": "Period (months)",
    "送校日期": "Send date", "备注": "Notes", "海外 vendor": "Overseas vendor", "海外": "Overseas", "国内": "Domestic",
    "动作": "Action", "设备 ID": "Device ID", "相对到期": "vs. due", "已送(天)": "Sent (days)", "2027省钱": "2027 savings",
    "人员": "People", "客户": "Customer", "开始": "Start", "状态": "Status", "省份": "Province", "结束": "End",
    "完成日期": "Done date", "工作日": "working days", "总数": "Total", "板卡": "Boards", "模块数": "Modules", "经理": "Manager",
    "轮换日期": "Rotation dates", "新增记录": "row added", "删除记录": "row deleted", "未指派": "unassigned",
    "未填日期": "no dates", "（至今天）": " (to today)", "（轮换，本人日期）": " (rotation, own dates)",
    "扣除的法定假日": "Deducted holidays", "补贴天数": "Allowance days", "出差日期": "Travel dates", "重叠": "Overlap",
    "选择员工": "Select person", "员工": "Person", "自然日": "Calendar days",
    "发现时间": "Found", "字段": "Field", "原来": "Before", "现在": "After", "红色": "Red",
    "料号": "Part number", "技术员": "Technician", "收货": "Received", "状态备注": "Status note", "状态天数": "Days in status",
    "时间": "Time", "谁": "Who", "板卡类型 × 数量": "Board type × qty", "任务键": "Task key", "DTG(天)": "DTG (days)",
    "TAT(工作日)": "TAT (working days)", "原因": "Reason", "周（周一起）": "Week (from Monday)", "DUT 状态": "DUT status",
    "打开 APEX ›": "Open APEX ›", "打开": "Open", "复制路径": "Copy path", "发给": "Send to", "负责人": "Owner",
    "已发送": "Sent", "已生成": "created", "还没发出": "not sent yet", "共发过": "sent",
    # run log page
    "检查发现": "Check findings", "步骤": "Step", "耗时": "Time", "结果": "Result", "刷新": "Refresh", "邮件": "Mail",
    "全部": "All", "只看失败/问题": "Failures / issues only", "搜索日志": "Search log", "搜索问题": "Search issues",
    "月份": "Month", "检查": "Check", "全部时间": "All time",
    "新发现": "Found", "已解决": "Resolved", "未解决": "Open", "月末仍未解决": "Still open at month end", "当前未解决": "Open now",
    "平均解决天数": "Avg. days to resolve", "未解决中最久（天）": "Oldest open (days)",
    "按检查项": "By check item", "按负责人": "By owner", "按客户": "By customer", "问题明细": "Issue details",
    "检查项": "Check item", "首次发现": "First found", "解决时间": "Resolved at", "解决方式": "Resolution", "解决": "Resolved",
    "最新说明": "Latest note", "天数": "Days", "严重度": "Severity", "没有记录": "No records",
    "本次新增": "new this run", "本次解决": "resolved this run", "检查结果异常": "abnormal check result",
    "现场收尾": "Onsite close-out", "Qing SO 缺失": "Qing SO missing",
    "每日自动": "Daily (scheduled)", "手动": "Manual", "失败": "Failed", "成功": "OK", "正在运行": "Running",
    "文件没变，跳过": "file unchanged, skipped", "跳过": "skipped", "新增/变更": "new/changed", "不变": "unchanged",
    "新任务": "new tasks", "记录": "records", "行": "rows", "标记已发送": "marked sent", "缺": "missing", "错误": "errors",
    "客户 APEX": "Customer APEX", "内部 APEX": "Internal APEX", "现场 SO": "Onsite SO", "标准清单": "Standards list",
    "现场排班": "Onsite schedule", "现场检查": "Onsite check", "Qing 检查": "Qing check", "邮件同步": "Mail sync", "看板生成": "Dashboard build",
    "邮件问题": "Mail problem", "邮件已发送": "Mail sent", "未填收件人": "no recipient",
    "星期一": "Mon", "星期二": "Tue", "星期三": "Wed", "星期四": "Thu", "星期五": "Fri", "星期六": "Sat", "星期日": "Sun",
    "严重": "severe", "有缺漏 ": "Gaps ",
    # check items and onsite close-out
    "OSS 编号": "OSS number", "01 发货清单": "01 Shipped equipment", "01 发货": "01 Shipped",
    "02 DUT 清单": "02 DUT list", "DUT 清单": "DUT list", "03 标准核查": "03 Standard verification", "03 核查": "03 Verify",
    "04 温湿度": "04 Temp & humidity", "05 证书": "05 Certificates", "证书齐全": "certificates complete",
    "06 校准数据": "06 Cal data", "06 数据": "06 Data", "SharePoint 归档": "SharePoint archive", "NI 网站": "NI website",
    "01 CK-001 版本": "01 CK-001 revision", "02 FM-002 版本": "02 FM-002 revision", "02 FM-003 版本": "02 FM-003 revision",
    "版本": "revision", "文件夹": "Folder",
    "已填": "filled", "已建": "created", "未建": "not created", "缺文件夹": "no folder", "缺文件": "no file", "空": "empty",
    "文件夹不存在": "folder does not exist", "里没有文件": ": no files", "里还没有": ": not yet", " 里没有 ": ": no ", "里没有": ": no ",
    "为空": " is empty", "打不开": "cannot open", "未归档": "not archived", "一致": "match", "无模板": "no template",
    "无需上传": "no upload needed", "不适用": "n/a", "查不了": "unavailable", "未知原因": "unknown reason",
    "无": "none", "文件": "file", "证书": "certificate", "无 ID": "no ID", "（无 ID）": "(no ID)", "没有找到": "No match for",
    "各位": "all", "位置": "Location", "Hi 各位": "Hi all",
    # holidays (allowance table)
    "本次已同步（覆盖）": "Synced this run (overwritten)", "本次已同步（新增）": "Synced this run (new)",
    "只在 SharePoint 上（服务器没有，未删除）": "Only on SharePoint (not on the server, not deleted)",
    "SharePoint 上的文件和服务器不一样": "SharePoint file differs from the server", "SharePoint 上缺这个文件": "Missing on SharePoint",
    "，任务结束后自动建档并同步": "; created and synced automatically after the job ends", "复制失败": "Copy failed",
    "多文件": "extra files", "同步到 SharePoint": "synced to SharePoint", "同步失败": "sync failed",
    "05 证书齐全": "05 Certificates complete", "未计入统计": "not counted", "刷新状态监视": "Refresh status monitor",
    "搜索明细": "Search details", "没找到": "Not found", "维修加校准": "Repair + calibration", "设备校准": "device calibration",
    "元旦": "New Year's Day", "农历除夕": "Spring Festival Eve", "春节": "Spring Festival", "清明节": "Qingming Festival",
    "劳动节": "Labour Day", "端午节": "Dragon Boat Festival", "中秋节": "Mid-Autumn Festival", "国庆节": "National Day",
    "补假": "substitute day", "休息日": "rest day", "调休": "swapped",
    # misc fragments
    "另有": "Also", "其中": "of which", "仅核对 SN": "SN checked only", "未核对": "not checked", "不上传": "not uploaded",
    "生效": "effective", "应使用": "should use", "用的是": "uses", "任务开始时": "when the job started",
    "排班计划": "schedule plan", "实际以 DUT 清单为准": "the DUT list is what counts", "校准日期": "cal date", "证书日期": "certificate date",
    "失败或中断": "failed or cut off", "最近一次刷新": "last refresh", "还没有刷新记录": "no refresh yet",
    "当前未解决问题": "open issues", "生成于": "generated", "过去": "Past", "封": "", "次": "",
}


PUNCT = [("，", ", "), ("：", ": "), ("；", "; "), ("（", " ("), ("）", ")"), ("、", ", "), ("。", ". "), ("！", "! "),
         ("？", "? "), ("“", '"'), ("”", '"'), ("‘", "'"), ("’", "'"), ("《", '"'), ("》", '"'), ("～", "~"), ("…", "...")]

_compiled: list | None = None


LONG = 10  # whole sentences go before the patterns, so e.g. '5 天后' inside them is not turned into '5 days后'


def _tables():
    global _compiled
    if _compiled is None:
        pats = [(re.compile(src), re.sub(r"\$(\d)", r"\\g<\1>", rep)) for src, rep in PATTERNS]
        keys = sorted(PHRASES, key=len, reverse=True)
        phrase = re.compile("|".join(map(re.escape, keys))) if keys else None
        longs = [k for k in keys if len(k) >= LONG]
        long_rx = re.compile("|".join(map(re.escape, longs))) if longs else None
        _compiled = [pats, phrase, long_rx]
    return _compiled


def translate(text: str) -> str:
    if not text or not CJK.search(text):
        return text
    pats, phrase, long_rx = _tables()
    if long_rx is not None:
        text = long_rx.sub(lambda m: PHRASES[m.group(0)], text)
    for rx, rep in pats:
        text = rx.sub(rep, text)
    if phrase is not None:
        text = phrase.sub(lambda m: PHRASES[m.group(0)], text)
    for a, b in PUNCT:
        text = text.replace(a, b)
    return re.sub(r" {2,}", " ", text).replace(" )", ")").replace("( ", "(").replace(" :", ":")


def translate_html(doc: str) -> str:
    """Translate the text between tags (not tag names or attributes other than title)."""
    doc = re.sub(r"(title=')([^']*)(')", lambda m: m.group(1) + translate(m.group(2)) + m.group(3), doc)
    return re.sub(r">([^<]+)<", lambda m: ">" + translate(m.group(1)) + "<", doc)


def script() -> str:
    """<script> with the switch logic; pages put <button id='lang' data-noi18n> somewhere and call nothing else."""
    tables = json.dumps({"patterns": PATTERNS, "phrases": PHRASES, "punct": PUNCT}, ensure_ascii=False).replace("</", "<\\/")
    return """<script>
(function(){
const I=%s;
const CJK=/[\\u3000-\\u303f\\u4e00-\\u9fff\\uff00-\\uffef]/;
const PAT=I.patterns.map(([s,r])=>[new RegExp(s,'g'),r]);
const keys=Object.keys(I.phrases).sort((a,b)=>b.length-a.length);
const esc=k=>k.replace(/[.*+?^${}()|[\\]\\\\]/g,'\\\\$&');
const PH=keys.length?new RegExp(keys.map(esc).join('|'),'g'):null;
const longs=keys.filter(k=>k.length>=%d);
const LG=longs.length?new RegExp(longs.map(esc).join('|'),'g'):null;
function tr(s){if(!s||!CJK.test(s))return s;if(LG)s=s.replace(LG,m=>I.phrases[m]);for(const[re,r]of PAT)s=s.replace(re,r);if(PH)s=s.replace(PH,m=>I.phrases[m]);
for(const[a,b]of I.punct)s=s.split(a).join(b);return s.replace(/ {2,}/g,' ').split(' )').join(')').split('( ').join('(').split(' :').join(':')}
let LANG=localStorage.getItem('csc-lang')==='en'?'en':'zh';
window.T=s=>LANG==='en'?tr(s):s;window.cscLang=()=>LANG;
const seen=new WeakMap(),ATTRS=['title','placeholder','aria-label'];
const skip=n=>{const e=n.nodeType===1?n:n.parentElement;return !e||e.closest('script,style,[data-noi18n]')};
function text(n){const v=n.nodeValue,o=seen.get(n);
if(LANG==='en'){if(o&&v===o[1])return;if(!CJK.test(v))return;const t=tr(v);seen.set(n,[v,t]);if(t!==v)n.nodeValue=t}
else if(o&&v===o[1]){n.nodeValue=o[0];seen.delete(n)}}
function attrs(e){let o=seen.get(e);for(const a of ATTRS){if(!e.hasAttribute(a))continue;const v=e.getAttribute(a);
if(LANG==='en'){if(o&&o[a]&&v===o[a][1])continue;if(!CJK.test(v))continue;o=o||{};o[a]=[v,tr(v)];seen.set(e,o);e.setAttribute(a,o[a][1])}
else if(o&&o[a]&&v===o[a][1]){e.setAttribute(a,o[a][0]);delete o[a]}}}
function walk(root){if(skip(root))return;if(root.nodeType===3){text(root);return}
const w=document.createTreeWalker(root,5,{acceptNode:n=>skip(n)?2:1});let n=root;
do{n.nodeType===3?text(n):attrs(n)}while((n=w.nextNode()))}
function links(){document.querySelectorAll('a[href^="csc-mail:"]').forEach(a=>{const h=a.getAttribute('href').split('?')[0];
a.setAttribute('href',LANG==='en'?h+'?lang=en':h)})}
function apply(){document.documentElement.lang=LANG==='en'?'en':'zh-CN';
window.__t0=window.__t0||document.title;document.title=LANG==='en'?tr(window.__t0):window.__t0;
walk(document.body);links();
const b=document.getElementById('lang');if(b){b.textContent=LANG==='en'?'中文':'English';b.title=LANG==='en'?'切换到中文':'Switch to English'}}
new MutationObserver(ms=>{for(const m of ms){if(m.type==='characterData')text(m.target);
else if(m.type==='attributes'){if(!skip(m.target))attrs(m.target)}
else{m.addedNodes.forEach(n=>{if(n.nodeType===1||n.nodeType===3)walk(n)});links()}}})
.observe(document.documentElement,{subtree:true,childList:true,characterData:true,attributes:true,attributeFilter:ATTRS});
window.setLang=l=>{LANG=l;localStorage.setItem('csc-lang',l);apply()};
const go=()=>{apply();const b=document.getElementById('lang');if(b)b.onclick=()=>setLang(LANG==='en'?'zh':'en')};
document.readyState==='loading'?document.addEventListener('DOMContentLoaded',go):go();
})();
</script>""" % (tables, LONG)
