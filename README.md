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

————————————————————————————————————————————————————

browser_response_import  
用于将从浏览器response获取的TweetDetailGraphQL数据导入webarchived_tweet_downloader归档（已适配新版x-web提供的GraphQL JSON、WaybackTweetHTMLCapture JSON）  
导入后会自动根据新导入的上级推文修复已存在的下级回复的上级回复链，并执行WTD的修复失效引用推文、修复缺失上级回复链、媒体下载、重新生成 HTML 和索引流程

python "browser_response_import.py" username "response.txt"  
支持txt/json/多个文件/文件夹

python "browser_response_import.py" scan username "response.txt"（或--scan）  
只读预览

--exclude-ids tweetid  
排除指定id推文不导入独立json

--restore-historical-profile  
开启时优先向前寻找本地最接近的历史推文恢复用户信息

--no-auto-repair-existing  
跳过修复已存在的下级回复的上级回复链  
--post-repair-all  
引用推文和上级回复链的修复流程扫描整个归档，而不只是本次新增或更新的 JSON  
--no-post-repair  
跳过对引用推文和上级回复链的修复  
--post-quote-depth 8  
--post-reply-depth 8  
自定义修复深度  
--post-repair-use-x-api  
允许修复时使用已配置的 X Developer API

--repair-existing-context  
修复导入器已导入的推文的上级回复链中缺失本地已有的上级回复的问题（de旧版本的bug用，只有用旧版本导入过的才需要跑，现在已经没这个bug了）

支持--json-only、--workers N、--help

————————————————————————————————————————————————————

wtd_archive_diagnose  
扫描归档文件缺失推文，生成诊断报告  

python wtd_archive_diagnose.py username

————————————————————————————————————————————————————

wtd_profile_editor  
用于修正json中的用户资料,兼容Twitter API v1 JSON、Twitter API v2 JSON、新旧版TweetDetail GraphQL Response JSON、WaybackHTML提取JSON

python wtd_profile_editor.py target "author_id" from ".json"  
从单个 JSON 提取指定用户资料到 CMD（输出可直接复制为 TXT）

python wtd_profile_editor.py target "author_id" depend "profile.txt" edit ".json/G:\归档\某账号\json"  
从 TXT 提取用户资料修改指定 JSON,支持一次修改整个文件夹
