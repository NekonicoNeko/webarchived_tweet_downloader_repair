download_archive.py 替换原版  

解决Windows兼容性问题  
JSON_TIMEOUT改为60解决频繁readtimeout=15的问题  
对上级回复链的查找顺序修改为wayback先于xAPI  
HTML生成已适配下级回复独立归档  
修复x_api_auths为空列表时无法.describe()的问题  
修复HTML将所有带评论树的根推文也显示在“回复”栏中的问题  
--refresh-snapshots改为增量合并机制  
增加了指定时间范围参数--tweet-after 2020-01-01 --tweet-before 2024-01-01，UTC时间，支持 YYYY-MM-DD 或 YYYYMMDD  
增加了修复引用推文参数--repair-quote-depth --quote-repair-scan  
增加blacklist功能：账号归档根目录中建立 excluded_tweet_ids.txt，每行一个推文 ID，blacklist中的推文 ID 不会进入 CDX/API 下载流程、snapshots清单  
修正了生成HTML时的实体转义（起因-尖括号><显示错误）  
HTML已适配多层引用链显示  
增加修复回复链/引用链时只通过本地修复的参数--local-only

————————————————————————————————————————————————————

browser_response_import  
用于将从浏览器response获取的TweetDetailGraphQL数据导入webarchived_tweet_downloader归档（已适配新版x-web提供的GraphQL JSON、WaybackTweetHTMLCapture JSON）  
导入后会自动根据新导入的上级推文修复已存在的下级回复的上级回复链，并执行WTD的修复失效引用推文、修复缺失上级回复链、媒体下载、重新生成 HTML 和索引流程  
含补录媒体索引功能

python "browser_response_import.py" username "response.txt"  
支持导入txt/json/多个文件/文件夹

① 读取并解析 Response  
        ↓  
② 验证推文并转换 JSON 数据  
        ↓  
③ 整理新导入 Response 的回复链/引用关系  
   ├─ 检查本次 Response 中的上级回复/引用  
   ├─ 从本地 JSON 查找缺失的上级回复/引用  
   └─ 补全能够验证的上级回复链/引用  
        ↓  
④ 利用新导入的数据自动修复本地旧回复/引用  
        ↓  
⑤ 保存新推文 JSON  
        ↓  
⑥ 更新 snapshots.json  
        ↓  
⑦ 自动从Wayback修复新导入内容仍然缺缺失的引用推文  
        ↓  
⑧ 自动从Wayback修复新导入内容仍然缺失的上级回复链  
        ↓  
⑨ 处理缺失媒体  
        ↓  
⑩ 生成 HTML 和索引  

--scan  
只读预览

--exclude-ids tweetid  
排除指定id推文不导入独立json，支持txt  
--restore-historical-profile  
开启时优先向前寻找本地最接近的历史推文恢复用户信息  
--tweetdetail-target-only  
只导入通过文件名识别的目标ID推文

--no-auto-repair-existing  
跳过⑥  
--no-post-repair  
跳过⑦⑧  
--post-quote-depth 8  
--post-reply-depth 8  
自定义修复深度  
--post-repair-use-x-api  
允许修复时使用已配置的 X Developer API

支持--json-only、--workers N、--help

python "browser_response_import.py" username media_import "media_import.txt"  
补录手动补充的媒体的索引  
媒体直接放进归档的media目录，txt每条格式：  
media=  
url=  

————————————————————————————————————————————————————

wtd_archive_diagnose  
扫描归档文件缺失推文+媒体，生成诊断报告  

python wtd_archive_diagnose.py username

————————————————————————————————————————————————————

wtd_profile_editor  
用于修正json中的用户资料,兼容Twitter API v1 JSON、Twitter API v2 JSON、新旧版TweetDetail GraphQL Response JSON、WaybackHTML提取JSON

python wtd_profile_editor.py target "author_id" from ".json"  
从单个 JSON 提取指定用户资料到 CMD（输出可直接复制为 TXT）

python wtd_profile_editor.py target "author_id" depend "profile.txt" edit ".json/G:\归档\某账号\json"  
从 TXT 提取用户资料修改指定 JSON,支持一次修改整个文件夹

————————————————————————————————————————————————————

manual-tweet-maker  
用于手动制作无法获取原始JSON/TweetDetail的已知推文，可通过导入器导入WTD归档  
附模板manual_tweet_template.txt

python "Manual-tweet-maker.py" "manual_tweet_template.txt"
将txt制作为推文json

--parent-json "上级推文.json"  
制作的推文作为此推文的下级回复

--author-profile-from "作者资料.json"  
从已知json复用指定author-id的用户信息

————————————————————————————————————————————————————

python "wtd_media_quality_upgrade.py" username  
扫描本地图片，对比高清url，本地低清图片自动质量升级，原id不可用生成诊断报告（配合媒体半自动恢复扩展使用）

媒体修复流程  

① 运行媒体质量升级脚本  
   │  
   ├── 自动升级旧地址可获取的高清图片  
   │  
   └── 生成「旧图床高清地址失效」HTML  
                 │  
② 运行 wtd_archive_diagnose  
   │  
   └── 生成「缺失媒体」HTML  
                 │  
③ Chrome 扩展读取两份报告  
   │  
   ├── 优先匹配缺失媒体  
   │     └── 自动下载、按旧名称保存  
   │  
   └── 再匹配旧高清地址失效媒体  
         ├── 下载现 URL 的 orig / large  
         ├── 与已有本地图片比较  
         └── 更高清才保存  
                 │  
④ 扩展生成统一 media_import.txt  
                 │  
⑤ 导入器一次性补录、升级媒体索引  
   │  
   ├── 更新所有共用旧文件的 URL  
   ├── 重建 HTML  
   └── 安全清理无引用旧文件  
