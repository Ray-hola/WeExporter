// 页面测试架的假接口（只用于开发）：check.cjs 用 addInitScript 在每次载入页面之前注入。
// 改写 window.fetch，只接 /api/ 开头的请求（/api/media 除外，它由 check.cjs 给假图），别的照常走网络。
// 返回的 JSON 形状、校验和出错文案照 weexporter_web.py 里对应的处理函数（GET 在 route_get，POST 在 App.action）。
//
// 假数据只在 fixture() 里定义一处，所有页共用；每次载入重新造一份，页面里的改动（标已读、开停组、存设置……）只留到下一次载入。
// 变体：页面地址带 ?state=名字[,名字…]，造好之后按 VARIANTS 里同名的函数依次改一遍（后面的任务往 VARIANTS 里加）。
// 给检查看的：window.__calls 是 POST 记录（{path, body}，path 如 "/api/inbox-read"）；
// window.__mock = {db, gets, queries, T0, pending}：db 是页面现在看到的假数据，gets 是每个 GET 接口被问了几次（如 gets.state），
// queries 是每个 GET 接口每次带的查询参数（如 queries.inbox.at(-1).before），pending 是还没回的假接口请求数。
(() => {
  if (location.origin !== "http://harness.test") return;  // about:blank 之类不装

  const T0 = 1797386400;  // 2026-12-16T10:00:00+08:00，同 check.cjs 冻结的时钟
  const CSRF = "harness-csrf";
  const POLL_CHOICES = [10, 30, 60, 120, 300, 600, 1800];
  const TYPE_FILTERS = ["text", "link", "channels", "image", "video", "file", "voice", "chat_record", "other"];
  const pad = (n) => String(n).padStart(2, "0");
  // Unix 秒 → 台北时间的各段（记录的 time、投递时间、活动时间都按台北）
  const tp = (ts) => {
    const d = new Date((ts + 8 * 3600) * 1000);
    return {date: `${d.getUTCFullYear()}-${pad(d.getUTCMonth() + 1)}-${pad(d.getUTCDate())}`,
      time: `${pad(d.getUTCHours())}:${pad(d.getUTCMinutes())}:${pad(d.getUTCSeconds())}`};
  };
  const iso = (ts) => `${tp(ts).date}T${tp(ts).time}+08:00`;  // wechat_records.taipei_iso
  const stamp = (ts) => `${tp(ts).date} ${tp(ts).time}`;      // 投递、目的地「最近一次」的时间
  const clock = (ts) => tp(ts).time;                            // 活动、上次检查的时间（时:分:秒）

  /* ---------- 假数据 ---------- */
  function fixture() {
    // 6 个会话：两个群、一个人、文件传输助手、一个名字为空的、一个所属组已删的
    const CHATS = {
      "123@chatroom": ["产品群·汽车AI", "group"],
      "789@chatroom": ["算力观察", "group"],
      "wxid_li4": ["李四", "private"],
      "filehelper": ["文件传输助手", "filehelper"],
      "456@chatroom": ["", "group"],      // 名字为空：列表上退到会话 id
      "wxid_wang5": ["王五", "private"],   // 所属的组删了：只剩收藏的那一条，groups 是空的
    };
    // 自己（本机登录的微信号，见 GET me）叫「Ray」；吴十的头像数据是坏的（check.cjs 的 avatar() 回不是图片的字节）
    const SENDERS = {"Ray": "wxid_me", "张三": "wxid_zhang3", "李四": "wxid_li4", "王五": "wxid_wang5", "赵六": "wxid_zhao6",
      "钱八": "wxid_qian8", "孙九": "wxid_sun9", "周七": "wxid_zhou7", "吴十": "wxid_bad"};
    const dl = (dest, group, ok, state, detail, ago) => ({id: dest, name: {web1: "我的机器人", imp1: "研究库", pull1: "本机拉取"}[dest],
      ok, detail, time: stamp(T0 - ago), group_id: group, state});
    // 一条收件箱里的消息：对外记录（wechat_cli_plus.build_record 去掉内部字段）+ 收件箱的 read、starred、groups、deliveries。
    // deliveries 存全部组的，给出去时按组筛（见 item）
    const msg = (chat, local, ago, sender, type, text, extra = {}) => {
      const ts = T0 - ago;
      const {state = {}, ...detail} = extra;
      return {schema: "wechat-message/1", id: `${chat}:${local}`, server_id: "", chat: {id: chat, name: CHATS[chat][0], kind: CHATS[chat][1]},
        sender: {id: SENDERS[sender] ?? "", name: sender}, time: iso(ts), timestamp: ts, type, text, links: [], wechat_type: 1,
        wechat_subtype: 0, ...detail, read: false, starred: false, groups: ["g1"], deliveries: [], ...state};
    };
    const mediaUrl = (k, p) => `/api/media?k=${k}&p=${encodeURIComponent(p)}&v=full`;
    const IMG = (hex) => `attach/0123456789abcdef0123456789abcdef/2026-12/Img/${hex.repeat(32 / hex.length)}`;
    // 公众号文章：卡片里是带跟踪参数的长链接，links 里是 wechat_pipeline.article_links 去掉 scene、锚点之后的
    const ART = "https://mp.weixin.qq.com/s?__biz=MzA5NjYwOTg0Mg==&mid=2651234567&idx=1&sn=0a1b2c3d4e5f60718293a4b5c6d7e8f9"
      + "&chksm=8b4e2f1abc39a60c7d8e9f0a1b2c3d4e5f6a7b8c9d";
    const ART_RAW = ART + "&scene=21#wechat_redirect";
    const ART2 = "https://mp.weixin.qq.com/s/abcDEF123";
    const SPH = "https://weixin.qq.com/sph/AbC123x";
    const ART3 = "https://mp.weixin.qq.com/s/J6Pcars456";
    const ok1 = dl("web1", "g1", true, "sent", "已发出", 50);

    const messages = [
      // 产品群·汽车AI（情报群）：文字、链接（这条发到研究库失败）、图片、视频、自己发的、引用
      msg("123@chatroom", 1031, 60, "张三", "text", `这篇讲端到端的值得看 ${ART2}`,
        {links: [{url: ART2, kind: "article", from: "text"}], state: {deliveries: [ok1]}}),
      msg("123@chatroom", 1030, 3 * 60, "赵六", "link", `[链接] 地平线 2026 Q3 财报解读：J6 系列出货创新高（汽车之心）\n${ART_RAW}\n营收同比增长 52%，城区 NOA 定点超过 20 家`,
        {wechat_type: 49, wechat_subtype: 5,
         link: {title: "地平线 2026 Q3 财报解读：J6 系列出货创新高", description: "营收同比增长 52%，城区 NOA 定点超过 20 家，J6P 下半年量产",
           url: ART_RAW, source: "汽车之心"},
         links: [{url: ART, kind: "article", from: "card", title: "地平线 2026 Q3 财报解读：J6 系列出货创新高"}],
         state: {deliveries: [dl("web1", "g1", true, "sent", "已发出", 170), dl("imp1", "g1", false, "failed", "连接失败：对方没有回应", 170)]}}),
      msg("123@chatroom", 1025, 12 * 60, "赵六", "image", "[图片]（200.0 KB）",
        {wechat_type: 3, image: {size: 204800},
         media: {kind: "image", available: true, url: mediaUrl("img", IMG("fedcba9876543210"))}}),  // 旧记录：没有宽高
      msg("123@chatroom", 1024, 12 * 60 + 40, "赵六", "video", "[视频] 0:15（2.2 MB）",
        {wechat_type: 43, video: {duration: 15, size: 2306867},
         media: {kind: "video", available: true, url: mediaUrl("video", "video/2026-12/0f1e2d3c4b5a69788796a5b4c3d2e1f0"), width: 720, height: 1280}}),
      msg("123@chatroom", 1020, 30 * 60, "Ray", "text", "收到，我晚点整理一份发群里", {state: {read: true}}),
      msg("123@chatroom", 1019, 31 * 60, "李四", "quote", "这个数字靠谱吗？\n  ↳ 张三：J6P 这一轮的定点名单出来了",
        {wechat_type: 49, wechat_subtype: 57,
         quote: {reply: "这个数字靠谱吗？", quoted: {sender: "张三", sender_id: "wxid_zhang3", server_id: "", type: "text", text: "J6P 这一轮的定点名单出来了"}},
         state: {read: true}}),
      // 算力观察（情报群）：视频号、视频号分享链接（下载中）、直播、小程序、笔记，再加 60 条昨天的、1 条三天前的（第一页之外）
      msg("789@chatroom", 520, 20 * 60, "钱八", "channels", "[视频号] 智驾观察：端到端方案三分钟讲清楚（3:05）",
        {wechat_type: 49, wechat_subtype: 51,
         channels: {author: "智驾观察", author_id: "v2_060000231003b20faec8c6e18d1cc0d2@finder", description: "端到端方案三分钟讲清楚：数据闭环、算力配额和量产节奏",
           object_id: "14123456789012345678", nonce_id: "1234567890123456789_0_0_0_0_0", media_type: "video", duration: 185,
           cover_url: "https://finder.video.qq.com/251/20304/stodownload?encfilekey=abc"},
         media: {kind: "cover", available: true, url: mediaUrl("finder", "Y2FjaGU6MjAyNi0xMi9hYmMvMzBfMTc5NjEzNzIwMA")}}),
      msg("789@chatroom", 519, 21 * 60, "钱八", "text", `这个讲得清楚 ${SPH}`, {links: [{url: SPH, kind: "channels", from: "text"}]}),
      msg("789@chatroom", 515, 40 * 60, "孙九", "channels_live", "[视频号直播] 算力观察室：今晚八点聊 GPU 配额与国产替代",
        {wechat_type: 49, wechat_subtype: 63, channels_live: {author: "算力观察室", author_id: "", description: "今晚八点聊 GPU 配额与国产替代"},
         state: {read: true}}),
      msg("789@chatroom", 512, 45 * 60, "孙九", "miniprogram", "[小程序] 汽车之心：2026 智驾算力排行榜",
        {wechat_type: 49, wechat_subtype: 33,
         miniprogram: {title: "2026 智驾算力排行榜", app_name: "汽车之心", app_id: "wx1234567890abcdef", page_path: "pages/rank/index.html", url: ""},
         state: {read: true}}),
      msg("789@chatroom", 510, 50 * 60, "孙九", "note", "[笔记] J6P 配额整理\n第一批 12 家，第二批 8 家",
        {wechat_type: 49, wechat_subtype: 24, note: {title: "J6P 配额整理", description: "第一批 12 家，第二批 8 家"}, state: {read: true}}),
      ...Array.from({length: 60}, (_, i) => msg("789@chatroom", 460 - i, 86400 + i * 600, ["钱八", "孙九", "周七"][i % 3], "text",
        ["H20 新一轮配额，大家看下对 Q1 的影响", "下午三点开会，讨论智驾供应链", "收到，晚点看", "端到端方案的数据闭环是关键"][i % 4] + `（#${i}）`,
        {state: {read: true}})),
      msg("789@chatroom", 300, 3 * 86400, "周七", "text", "配额表第一版发群里了，大家先看", {state: {read: true}}),
      // 李四（情报群、暂停的供应链组都有）：文件、语音
      msg("wxid_li4", 88, 60 * 60, "李四", "file", "[文件] Q3 财报.pdf（1.5 MB）",
        {wechat_type: 49, wechat_subtype: 6, file: {name: "Q3 财报.pdf", size: 1572864, ext: "pdf"},
         media: {kind: "file", available: true, url: mediaUrl("file", "2026-12/UTMg6LSi5oqlLnBkZg")}, state: {groups: ["g1", "g3"]}}),
      msg("wxid_li4", 87, 62 * 60, "李四", "voice", "[语音] 4 秒",
        {wechat_type: 34, voice: {duration: 4, transcript: ""},
         media: {kind: "voice", available: true, url: mediaUrl("voice", "-5764607523034234880")}, state: {groups: ["g1", "g3"]}}),
      // 文件传输助手、名字为空的群（随手记）
      msg("filehelper", 12, 100 * 60, "Ray", "text", "记一下：周五前把 J6P 配额表发给老王",
        {state: {read: true, groups: ["g2"], deliveries: [dl("pull1", "g2", true, "taken", "已被取走", 95 * 60)]}}),
      // 名字为空的群里更早的几条（都读过）：带宽高的三张图（横的、竖的、特别细长的）、带缩略图的链接、一条系统消息（发送人两个空串）
      ...[[25, 300, 200, "周七", "a1b2"], [26, 200, 300, "吴十", "c3d4"], [27, 40, 1200, "周七", "e5f6"]].map(([local, width, height, who, hex], i) =>
        msg("456@chatroom", local, (99 - i) * 60, who, "image", "[图片]（36.0 KB）", {wechat_type: 3, image: {size: 36864},
          media: {kind: "image", available: true, url: mediaUrl("img", IMG(hex)), width, height}, state: {read: true, groups: ["g2"]}})),
      msg("456@chatroom", 28, 96 * 60, "周七", "link", `[链接] J6P 量产车型一览（汽车之心）\n${ART3}`,
        {wechat_type: 49, wechat_subtype: 5,
         link: {title: "J6P 量产车型一览", description: "首批 12 款车型，城区 NOA 全系标配", url: ART3, source: "汽车之心",
           thumb_url: "https://mmbiz.qpic.cn/mmbiz_jpg/abc/0"},
         links: [{url: ART3, kind: "article", from: "card", title: "J6P 量产车型一览"}], state: {read: true, groups: ["g2"]}}),
      msg("456@chatroom", 29, 95 * 60, "", "system", "「周七」邀请「吴十」加入了群聊", {wechat_type: 10000, state: {read: true, groups: ["g2"]}}),
      msg("456@chatroom", 33, 90 * 60, "周七", "text", "群名没设，消息照常收", {state: {groups: ["g2"]}}),
      // 王五：组删了，收藏的这条留着
      msg("wxid_wang5", 5, 2 * 86400, "王五", "text", "这份名单先别外传，周五一起过", {state: {read: true, starred: true, groups: []}}),
    ];

    // 只在微信里的历史（没进监控记录，GET messages 才看得到）：产品群·汽车AI 更早的 120 条，十分钟一条、四个人轮着发（含自己），
    // 加上面产品群的 6 条一共 126 条，会话页 50 条一页够翻三页。第 120 条最新（一小时前）
    const history = Array.from({length: 120}, (_, k) => msg("123@chatroom", 100 + k, 3600 + (119 - k) * 600, ["张三", "李四", "赵六", "Ray"][k % 4],
      "text", `第 ${k + 1} 条历史：` + ["地平线的定点名单还在更新", "城区 NOA 的数据闭环怎么做", "收到，周会上过一遍", "算力配额下周再对一次"][k % 4]));

    // 3 个组：监控中、监控中且单独设了刷新间隔、已暂停（monitor-state.json 里存的样子，status() 再加 forwarded 这些）
    const group = (id, name, chats, extra) => ({id, name, source_id: "wechat-1a2b3c4d5e6f", chats, destinations: [], types: [],
      include: [], exclude: [], senders: [], archive: true, channels: true, poll_sec: null, notify: false, running: true, ...extra});
    const groups = [
      group("g1", "情报群", ["123@chatroom", "789@chatroom", "wxid_li4"], {destinations: ["web1", "imp1"]}),
      group("g2", "随手记", ["filehelper", "456@chatroom"], {destinations: ["pull1"], types: ["text", "link"], include: ["配额"],
        exclude: ["广告"], channels: false, poll_sec: 60, notify: true}),
      group("g3", "供应链", ["wxid_li4"], {running: false}),
    ];

    // 目的地（DestinationStore.public()）：webhook 最近成功、WeImporter 最近失败、拉取口还没人来取过
    const dests = [
      {id: "web1", name: "我的机器人", type: "webhook", url: "https://bot.example.org/hooks/wechat", content: "records",
       created: "2026-12-01 09:00:00", last: {time: stamp(T0 - 50), ok: true, detail: "已发出"}},
      {id: "imp1", name: "研究库", type: "weimporter", url: "https://import.example.org", content: "records",
       created: "2026-12-02 10:30:00", last: {time: stamp(T0 - 170), ok: false, detail: "连接失败：对方没有回应"}},
      {id: "pull1", name: "本机拉取", type: "pull", url: "", content: "records", created: "2026-12-03 14:00:00", last: null},
    ];

    // 会话列表（/api/sessions）：微信里的会话，比收件箱里的多两个没监控的
    const sessions = [
      ["123@chatroom", "产品群·汽车AI", true, 4, "张三: 这篇讲端到端的值得看", T0 - 60],
      ["789@chatroom", "算力观察", true, 2, "钱八: [视频号] 智驾观察", T0 - 20 * 60],
      ["wxid_li4", "李四", false, 2, "[语音] 4 秒", T0 - 60 * 60],
      ["999@chatroom", "智驾供应链交流群（2）", true, 0, "钱八: 地平线 J6P 定点", T0 - 80 * 60],
      ["456@chatroom", "", true, 1, "周七: 群名没设，消息照常收", T0 - 90 * 60],
      ["filehelper", "文件传输助手", false, 0, "记一下：周五前把 J6P 配额表发给老王", T0 - 100 * 60],
      ["wxid_zhou7", "周七", false, 0, "好的，明天对一下", T0 - 86400 - 3600],
      ["wxid_wang5", "王五", false, 0, "这份名单先别外传，周五一起过", T0 - 2 * 86400],
    ].map(([username, chat, is_group, unread, last_message, ts]) => ({chat, username, is_group, unread, last_message,
      time: `${tp(ts).date.slice(5)} ${tp(ts).time.slice(0, 5)}`}));

    // 联系人目录（GET contacts、GET contact）：contact 表里该列出来的 40 行（wechat_contacts.load 分类之后的），4 个群、3 个公众号、2 个企业微信、31 个好友，
    // 好友的分组字母有缺的（没有 E、I、P、U、V），有归「#」的（数字、符号开头、没有拼音）。自己（wxid_me）、文件传输助手、群里的陌生人不在里面。
    // 每行：[微信号, kind, 昵称, 备注, 自定义微信号, 签名（好友是个性签名，公众号是简介）, 全拼, 首字母, 备注全拼, 备注首字母]（同 contact 表的列，拼音照真库是大小写混的）
    const contacts = [
      ["123@chatroom", "group", "产品群·汽车AI", "", "", "", "chanpinqunqicheAI", "CPQQCAI", "", ""],
      ["789@chatroom", "group", "算力观察", "", "", "", "suanliguancha", "SLGC", "", ""],
      ["999@chatroom", "group", "智驾供应链交流群（2）", "", "", "", "zhijiagongyinglianjiaoliuqun2", "ZJGYLJLQ2", "", ""],
      ["456@chatroom", "group", "", "", "", "", "", "", "", ""],   // 群名没设：名字退到微信号
      ["gh_auto", "official", "汽车之心", "", "", "汽车科技媒体，每天看懂智能车", "qicheshixin", "QCZX", "", ""],
      ["gh_zj", "official", "智驾观察", "", "zhijia_gc", "", "zhijiaguancha", "ZJGC", "", ""],
      ["gh_36", "official", "36氪", "", "", "让一部分人先看到未来", "36ke", "36K", "", ""],
      ["zhangwei@openim", "openim", "张伟", "", "", "", "zhangwei", "ZW", "", ""],
      ["lina@openim", "openim", "李娜", "", "", "", "lina", "LN", "", ""],
      // 阿杰：有备注（名字、拼音按备注），昵称不同、有自定义微信号、两行的个性签名
      ["wxid_a", "friend", "Jay", "阿杰", "jay_run", "爱跑步，也爱代码\n周末去越野", "jay", "J", "ajie", "AJ"],
      ["wxid_amei", "friend", "阿美", "", "", "", "amei", "AM", "", ""],
      ["wxid_alice", "friend", "Alice", "", "alice_w", "", "Alice", "A", "", ""],
      ["wxid_b", "friend", "Bob", "", "", "", "", "", "", ""],   // 没有拼音：按名字首字母分到 B
      ["wxid_bai", "friend", "白露", "", "", "", "bailu", "BL", "", ""],
      ["wxid_chen", "friend", "陈晨", "", "chenchen88", "", "chenchen", "CC", "", ""],
      ["wxid_cao", "friend", "曹操", "老曹", "", "", "caocao", "CC", "laocao", "LC"],   // 备注「老曹」：分到 L
      ["wxid_ding", "friend", "丁一", "", "", "", "dingyi", "DY", "", ""],
      ["wxid_fang", "friend", "方舟", "", "", "", "fangzhou", "FZ", "", ""],
      ["wxid_gao", "friend", "高远", "", "", "", "gaoyuan", "GY", "", ""],
      ["wxid_he", "friend", "何夕", "", "", "", "hexi", "HX", "", ""],
      ["wxid_jin", "friend", "金鑫", "", "", "", "jinxin", "JX", "", ""],
      ["wxid_kong", "friend", "孔明", "", "", "", "kongming", "KM", "", ""],
      ["wxid_li4", "friend", "李四", "", "lisi_auto", "", "lisi", "LS", "", ""],
      ["wxid_ma", "friend", "马克", "", "", "", "make", "MK", "", ""],
      ["wxid_ning", "friend", "宁静", "", "", "", "ningjing", "NJ", "", ""],
      ["wxid_ou", "friend", "欧阳", "", "", "", "ouyang", "OY", "", ""],
      ["wxid_qian8", "friend", "钱八", "", "", "", "qianba", "QB", "", ""],
      ["wxid_ren", "friend", "任远", "", "", "", "renyuan", "RY", "", ""],
      ["wxid_sun9", "friend", "孙九", "", "", "", "sunjiu", "SJ", "", ""],
      ["wxid_sam", "friend", "Sam", "", "", "只发干货", "Sam", "S", "", ""],
      ["wxid_tang", "friend", "唐宁", "", "", "", "tangning", "TN", "", ""],
      ["wxid_wang5", "friend", "王五", "", "", "", "wangwu", "WW", "", ""],
      ["wxid_bad", "friend", "吴十", "", "", "", "wushi", "WS", "", ""],
      ["wxid_xu", "friend", "徐来", "", "", "", "xulai", "XL", "", ""],
      ["wxid_yang", "friend", "杨帆", "", "", "", "yangfan", "YF", "", ""],
      ["wxid_zhang3", "friend", "张三", "", "", "", "zhangsan", "ZS", "", ""],
      ["wxid_zhao6", "friend", "赵六", "", "", "", "zhaoliu", "ZL", "", ""],
      ["wxid_zhou7", "friend", "周七", "", "", "", "zhouqi", "ZQ", "", ""],
      ["wxid_num", "friend", "2号机", "", "", "", "2haoji", "2HJ", "", ""],   // 数字开头：归「#」
      ["wxid_star", "friend", "☆星星", "", "", "", "", "", "", ""],          // 符号开头、没有拼音：归「#」
    ].map(([id, kind, nick, remark, alias, signature, qp, pyi, rqp, rpyi]) => ({id, kind, nick, remark, alias, signature, qp, pyi, rqp, rpyi}));
    // 群成员（GET contact 的 members 按这个顺序取前 40 个，同 wechat_contacts._members 群主在前）：产品群 45 人（群主张三、李四、赵六、自己，再 41 个只在群里见过的人），
    // 算力观察 4 人；别的群没有成员表
    const members = {
      "123@chatroom": [["wxid_zhang3", "张三"], ["wxid_li4", "李四"], ["wxid_zhao6", "赵六"], ["wxid_me", "Ray"],
        ...Array.from({length: 41}, (_, i) => [`wxid_m${pad(i)}`, `成员${pad(i)}`])],
      "789@chatroom": [["wxid_qian8", "钱八"], ["wxid_sun9", "孙九"], ["wxid_zhou7", "周七"], ["wxid_me", "Ray"]],
    };

    const STEP = (key, title, state, summary, action = "", label = "") => ({key, title, state, summary, cause: "", next: "", action,
      action_label: label, blocked_by: [], run_id: null});
    return {
      csrf: CSRF,
      me: {id: "wxid_me", name: "Ray"},  // GET me：本机登录的微信号和昵称（App.me）
      contacts,
      members,
      messages,
      history,
      groups,
      // Monitor.stats：「组id/会话」→ 这次控制台进程里转发了几条、最近一次
      stats: {"g1/123@chatroom": {forwarded: 12, last: clock(T0 - 60)}, "g1/789@chatroom": {forwarded: 5, last: clock(T0 - 20 * 60)},
        "g2/filehelper": {forwarded: 1, last: clock(T0 - 95 * 60)}},
      activity: [  // 新的在前（Monitor.status 给的是倒过来的最近 60 条）
        {time: clock(T0 - 50), kind: "sent", group: "g1", group_name: "情报群", chat: "产品群·汽车AI", detail: "1 → 我的机器人：已发出"},
        {time: clock(T0 - 170), kind: "error", group: "g1", group_name: "情报群", chat: "产品群·汽车AI", detail: "1 → 研究库：连接失败：对方没有回应"},
        {time: clock(T0 - 20 * 60), kind: "captured", group: "g1", group_name: "情报群", chat: "算力观察", detail: "2 条新消息"},
      ],
      started: "08:00:00",
      last_check: clock(T0 - 2),
      settings: {poll_sec: 30, retention_days: 30, archive_dir: "~/Downloads/微信消息", channels_dir: "~/Downloads/视频号",
        quiet: {on: false, from: "23:00", to: "08:00"}, badge: true, notify_errors: true, launch_at_login: false,
        auto_download_update: true, feed: {on: true, host: "127.0.0.1", port: 8766}},
      feed_error: "",
      dests,
      // 发件流（Outbox.statuses）：webhook 排着 2 批，研究库搁置了一批
      outbox: {
        web1: {queued: 2, parked: [], last_sent: stamp(T0 - 50), hold: null},
        imp1: {queued: 0, parked: [{batch_id: "41f0c2d9e8b7a6f5e4d3c2b1a09f8e7d6c5b4a39281706f5e4d3c2b1a0f9e8d7", seq: 41, count: 3,
          reason: "连接失败：对方没有回应", created: T0 - 3600}], last_sent: stamp(T0 - 86400), hold: null},
        pull1: {queued: 1, parked: [], last_sent: stamp(T0 - 95 * 60), hold: null},
      },
      outbox_error: "",
      inbox_ver: 1,
      inbox_rev: 0,  // 读 state 时按「消息 id + 组」有没有新的往上加（见 inboxRev）
      outbox_ver: 1,
      jobs: [],  // 提取历史的任务
      sessions,
      // /api/state.setup = pipeline.setup_status + Setup.summary
      setup: {state: "ready", wechat_running: true, wechat_cli: "/Applications/微信监控转发.app/Contents/Resources/wechat-cli",
        cards: true, images: true, voice: true, done: true, attention: false, translocated: false},
      steps: [
        STEP("disk", "完全磁盘访问权限", "ok", "能读到微信的数据目录"),
        STEP("appmgmt", "App 管理权限", "ok", "重签或更新微信成功过"),
        STEP("wechat", "微信", "ok", "已装 4.1.0，不比腾讯官网旧"),
        STEP("sign", "重新签名微信", "ok", "微信已重签，能读它的内存"),
        STEP("login", "打开并登录微信", "skip", "不需要"),
        STEP("keys", "提取数据库密钥", "ok", "有 8 个数据库密钥", "extract", "提取密钥"),
        STEP("read", "读到消息", "ok", "能读到会话列表", "check", "再读一次"),
      ],
      wechat: {version: "4.1.0", official: {version: "4.1.0", size: 389000000}, signature: "adhoc+task_allow"},
      // Updater.info：已是最新
      app: {version: "1.0.0", latest: null, url: null, bundled: true, can_update: true, updated_from: null,
        update: {state: "up_to_date", checked_at: T0 - 3600, size: null, notes: "", progress: null, error: "", error_action: ""}},
      // /api/channels
      channels: {yuanbao: {logged_in: true, expired: false},
        jobs: [{id: "AbC123x", state: "进行中", stage: "下载视频", done: 3500000, total: 10000000, error: "", folder: ""}],
        items: [{folder: "2026-12-15_智驾观察_Qq1", id: "Qq1", share_url: "https://weixin.qq.com/sph/Qq1", author: "智驾观察",
          description: "端到端方案三分钟讲清楚：数据闭环、算力配额和量产节奏", create_time: T0 - 2 * 86400, downloaded_at: T0 - 86400,
          size: 10485760, video: true, cover: true, summary: ""}],
        out_dir: "/Users/me/Downloads/视频号"},
    };
  }

  // 变体：?state=名字 时载入之后按这里改假数据。函数拿到 db、直接改
  const VARIANTS = {
    // 目的地都好：研究库（WeImporter）最近一次也发出去了，发件流里它搁置的那批也处理掉了（拉取口 last 一直是 null，不算坏）
    "dests-ok": (db) => {
      db.dests.find((d) => d.id === "imp1").last = {time: stamp(T0 - 30), ok: true, detail: "已发出"};
      db.outbox.imp1.parked = [];
    },
    // 发件流里：webhook（我的机器人）有一批搁置了。真的推送失败只写在这里，目的地的 last 只有手动「测试」才会写
    "dest-parked": (db) => {
      db.outbox.web1.parked = [{batch_id: "7a1b2c3d4e5f60718293a4b5c6d7e8f9a0b1c2d3e4f5061728394a5b6c7d8e9f", seq: 7, count: 2,
        reason: "对方不收这批（HTTP 400）", created: T0 - 600}];
    },
    // 发件流里：webhook 要人处理（令牌不对，permanent 挂起，until 是 0）
    "dest-paused": (db) => { db.outbox.web1.hold = {until: 0, reason: "令牌不对", permanent: true}; },
    // 发件流里：webhook 失败后在退避（不是永久的，到 until 为止自己会再发）
    "dest-backoff": (db) => { db.outbox.web1.hold = {until: T0 + 120, reason: "连接失败", permanent: false}; },
    // 发件流打不开（outbox.db 坏了）：state 带原因，拉取口跟着起不来（weexporter_web.App 里 feed_error = outbox_error）；页面不会再去读 /api/outbox
    "outbox-down": (db) => {
      db.outbox_error = "发件流打不开（outbox.db：database is locked），往目的地发都先停着；修好或挪走这个文件后重启控制台";
      db.feed_error = db.outbox_error;
    },
    // 拉取口没开
    "feed-off": (db) => { db.settings.feed.on = false; },
    // 文件传输助手（随手记）里多出 120 条未读（比别的会话都旧）：监控页左栏的未读数写 99+；看到即已读快速滚过的那一节也用它
    "flood": (db) => {
      const base = db.messages.find((m) => m.id === "filehelper:12");
      for (let i = 0; i < 120; i++) {
        db.messages.push({...structuredClone(base), id: `filehelper:${2000 + i}`, timestamp: base.timestamp - 600 - i, read: false, deliveries: []});
      }
    },
    // 监控页左栏的预览：产品群最新一条变成链接（赵六发的），名字空的群最新一条是自己发的，文件传输助手最新一条在昨天
    "row-variety": (db) => {
      db.messages = db.messages.filter((m) => m.id !== "123@chatroom:1031");
      const mine = db.messages.find((m) => m.id === "456@chatroom:33");
      db.messages.push({...structuredClone(mine), id: "456@chatroom:34", sender: {id: "wxid_me", name: "Ray"}, text: "收到",
        timestamp: mine.timestamp + 60, read: true});
      db.messages.find((m) => m.id === "filehelper:12").timestamp = T0 - 86400;
    },
    // 出错提示（监控页左栏红字、消息流顶上、组设置顶栏）：最新一条活动是产品群·汽车AI（情报群）刚出的错
    "chat-error": (db) => {
      db.activity.unshift({time: clock(T0 - 5), kind: "error", group: "g1", group_name: "情报群", chat: "产品群·汽车AI", detail: "1 → 研究库：连接失败：对方没有回应"});
    },
    // 往前翻页（/api/inbox 带 before）的请求慢 600 毫秒回：通知点进来往前找的时候来得及走开；要找的那条（三天前的）还没读，找到会标已读
    "slow-older": (db) => {
      db.delay = (url) => (url.pathname === "/api/inbox" && url.searchParams.has("before") ? 600 : 0);
      db.messages.find((m) => m.id === "789@chatroom:300").read = false;
    },
    // 监控页看到即已读：按 id 标已读（inbox-read {ids}）回 500；检查里把 db.readFails 改回 false 就恢复。按会话、按组标已读不受影响
    "read-fails": (db) => { db.readFails = true; },
    // 监控页请求量：随手记（g2）有 3 条未读（名字为空的群那条链接、群名没设那条，文件传输助手那条）
    "g2-unread": (db) => { for (const id of ["456@chatroom:28", "filehelper:12"]) db.messages.find((m) => m.id === id).read = false; },
    // 监控页「全部」：产品群张三连着发的一组（group 1050），第一条之后算力观察的钱八插了一句；检查里再推这组的第二条
    "interleaved": (db) => {
      const base = db.messages.find((m) => m.id === "123@chatroom:1031"), other = db.messages.find((m) => m.id === "789@chatroom:519");
      db.messages.push({...structuredClone(base), id: "123@chatroom:1050", timestamp: T0 - 50, time: iso(T0 - 50), text: "先说一句", links: [], read: true, deliveries: [],
        group: {id: "123@chatroom:1050", index: 0}},
      {...structuredClone(other), id: "789@chatroom:530", timestamp: T0 - 30, time: iso(T0 - 30), text: "插一句", links: [], read: true, deliveries: []});
    },
    // 监控页「全部」：算力观察 520 是一组的第一条（检查里再推这组的第二条 521）；它之后名字为空的群又来了 12 条，往上翻能把 520 放成眼前第一块
    "group-top": (db) => {
      db.messages.find((m) => m.id === "789@chatroom:520").group = {id: "789@chatroom:520", index: 0};
      const base = db.messages.find((m) => m.id === "456@chatroom:33");
      for (let i = 0; i < 12; i++) {
        const ts = T0 - 1100 + i * 60;
        db.messages.push({...structuredClone(base), id: `456@chatroom:${700 + i}`, timestamp: ts, time: iso(ts), text: `后来的第 ${i + 1} 条`, read: true, deliveries: []});
      }
    },
    // 监控页算力观察：第一页最早那条（416，周七）和第二页最新那条（415）是同一个人 60 秒内连着发的一组，跨在两页中间
    "straddle": (db) => {
      const [a, b] = ["789@chatroom:415", "789@chatroom:416"].map((id) => db.messages.find((m) => m.id === id));
      Object.assign(a, {sender: structuredClone(b.sender), timestamp: b.timestamp - 60, time: iso(b.timestamp - 60), group: {id: a.id, index: 0}});
      b.group = {id: a.id, index: 1};
    },
    // 监控页：检查里把 db.slow 设成 true 之后，/api/inbox 的第一页（轮询刷新）慢 600 毫秒、往前翻页慢 1200 毫秒才回；
    // db.starts 按先后记每个 /api/inbox 请求发出时带不带 before
    "slow-refresh": (db) => {
      db.starts = [];
      db.delay = (url) => {
        if (url.pathname !== "/api/inbox") return 0;
        db.starts.push(url.searchParams.has("before"));
        return db.slow ? (url.searchParams.has("before") ? 1200 : 600) : 0;
      };
    },
    // 监控页看到即已读：产品群里多一块比整个消息区还高的（连着发的 40 条算一块，一小时前、未读），排在原来六条的下面
    "tall-block": (db) => {
      const base = db.messages.find((m) => m.id === "123@chatroom:1031");
      for (let i = 0; i < 40; i++) {
        const ts = T0 - 3600 + i;
        db.messages.push({...structuredClone(base), id: `123@chatroom:${3000 + i}`, timestamp: ts, time: iso(ts), links: [], read: false, deliveries: [],
          group: {id: "123@chatroom:3000", index: i},
          text: `第 ${i + 1} 段：智驾算力的需求还在涨，各家的配额和排期都在重新谈，这一段故意写得长一点，让它在气泡里排成三行。`});
      }
    },
    // 监控页：一个监控组都没有
    "no-groups": (db) => { db.groups = []; },
    // 监控页左栏：多两个还没收到过消息的组，一个在监控（新闻源）、一个暂停了（备用），排在最后、按建组先后
    "empty-group": (db) => {
      const blank = {source_id: "wechat-1a2b3c4d5e6f", destinations: [], types: [], include: [], exclude: [], senders: [], archive: true, channels: true,
        poll_sec: null, notify: false};
      db.groups.push({...blank, id: "g4", name: "新闻源", chats: ["999@chatroom", "wxid_zhou7"], running: true},
        {...blank, id: "g5", name: "备用", chats: ["wxid_zhou7"], running: false});
    },
    // 监控页左栏的时间：供应链（李四）最新一条在昨天；多一个组「旧闻」，只有王五那条两天前的（12/14）
    "group-times": (db) => {
      for (const m of db.messages) if (m.chat.id === "wxid_li4") m.timestamp -= 86400;
      db.messages.find((m) => m.id === "wxid_wang5:5").groups = ["g4"];
      db.groups.push({id: "g4", name: "旧闻", source_id: "wechat-1a2b3c4d5e6f", chats: ["wxid_wang5"], destinations: [], types: [], include: [], exclude: [],
        senders: [], archive: true, channels: true, poll_sec: null, notify: false, running: true});
    },
    // 监控页左栏：一个组的名字长到一行放不下
    "long-group-name": (db) => { db.groups[0].name = "情报群·智驾算力每日汇总（只限内部讨论，请勿外传）"; },
    // 监控页：产品群里两条没有标题的链接卡片（最新的两条），一条什么都没有、只剩网址，一条有来源名
    "titleless-link": (db) => {
      const base = db.messages.find((m) => m.id === "123@chatroom:1030");
      const url = "https://example.org/report/2026?id=42";
      const card = (local, ago, source) => ({...structuredClone(base), id: `123@chatroom:${local}`, timestamp: T0 - ago, time: iso(T0 - ago),
        text: `[链接] ${url}`, link: {title: "", description: "", url, source}, links: [{url, kind: "article", from: "card"}], read: true, deliveries: []});
      db.messages.push(card(1040, 30, ""), card(1041, 40, "汽车之心"));
    },
    // 认不出自己（还没有密钥、读不到联系人库）：GET me 给两个空串，谁都不算自己发的
    "me-unknown": (db) => { db.me = {id: "", name: ""}; },
    // 链接卡片的缩略图取不到：名字为空的群里那条链接的缩略图地址换成 check.cjs 回 404 的（路径里有 /gone/）
    "thumb-404": (db) => { db.messages.find((m) => m.id === "456@chatroom:28").link.thumb_url = "https://mmbiz.qpic.cn/mmbiz_jpg/gone/0"; },
    // 联系人页：几千个联系人（多 3000 个好友、300 个群），首屏只画一块、头像只取露出来的、搜索不卡。好友的拼音首字母轮着 a–z
    "many": (db) => {
      const blank = {remark: "", alias: "", signature: "", rqp: "", rpyi: ""};
      for (let i = 0; i < 3000; i++) {
        const l = String.fromCharCode(97 + (i % 26));
        db.contacts.push({...blank, id: `wxid_many${i}`, kind: "friend", nick: `好友${i}`, qp: `${l}haoyou${i}`, pyi: `${l.toUpperCase()}HY`});
      }
      for (let i = 0; i < 300; i++) db.contacts.push({...blank, id: `${9000 + i}@chatroom`, kind: "group", nick: `群${i}`, qp: `qun${i}`, pyi: "Q"});
    },
    // 联系人页：一个企业微信联系人都没有（不出「企业微信」这一段）
    "no-openim": (db) => { db.contacts = db.contacts.filter((c) => c.kind !== "openim"); },
    // 联系人页：联系人库读不到（还没有密钥）：GET contacts 是空列表
    "no-contacts": (db) => { db.contacts = []; },
    // 监控页：四种目的地类型都有（比平时多一个前哨链接网关）
    "all-dest-types": (db) => {
      db.dests.push({id: "qs1", name: "前哨网关", type: "qianshao", url: "https://gateway.example.org", content: "records", created: "2026-12-04 09:00:00", last: null});
    },
    // 监控页「全部会话 ▾」：情报群多监控 40 个群（每个一条读过的消息，比原来的都旧），「全部」的下拉一共 47 项，比窗口高得多
    "many-chats": (db) => {
      const base = db.messages.find((m) => m.id === "123@chatroom:1031");
      for (let i = 0; i < 40; i++) {
        const chat = `${5000 + i}@chatroom`, ts = T0 - 4 * 86400 - i * 60;
        db.groups[0].chats.push(chat);
        db.messages.push({...structuredClone(base), id: `${chat}:1`, chat: {id: chat, name: `智驾群${pad(i)}`, kind: "group"}, timestamp: ts, time: iso(ts),
          text: `第 ${i + 1} 个群的消息`, links: [], read: true, deliveries: []});
      }
    },
    // 会话页：微信里另有一个也叫「李四」的会话（wxid_li4b，排在原来那个后面），有一条自己的消息。按名字查上游认的是排前面的那个（假接口同上游，取第一个）
    "same-name": (db) => {
      const ts = T0 - 30 * 60, li4 = db.sessions.findIndex((s) => s.username === "wxid_li4");
      db.sessions.splice(li4 + 1, 0, {...db.sessions[li4], username: "wxid_li4b", unread: 0, last_message: "我是另一个李四"});
      db.history.push({...structuredClone(db.history[0]), id: "wxid_li4b:1", chat: {id: "wxid_li4b", name: "李四", kind: "private"},
        sender: {id: "wxid_li4b", name: "李四"}, timestamp: ts, time: iso(ts), text: "我是另一个李四"});
    },
    // 联系人页：GET contacts 慢 800 毫秒才回（目录读到之前，列表下面写「正在读取…」）；db.contactsAsked 记发出了几次（gets 要等回了才记）
    "slow-contacts": (db) => {
      db.contactsAsked = 0;
      db.delay = (url) => (url.pathname === "/api/contacts" ? (db.contactsAsked++, 800) : 0);
    },
  };

  const db = fixture();
  for (const name of (new URLSearchParams(location.search).get("state") || "").split(",").filter(Boolean)) {
    if (!VARIANTS[name]) console.error(`mock.js：没有 ${name} 这个变体`);
    else VARIANTS[name](db);
  }
  const gets = {};
  const queries = {};
  window.__calls = [];
  window.__mock = {db, gets, queries, T0, pending: 0};

  /* ---------- 和后端同样算法的几样 ---------- */
  class Bad extends Error {
    constructor(message, status = 400) { super(message); this.status = status; }
  }
  const str = (v) => typeof v === "string";
  const findGroup = (id) => db.groups.find((g) => g.id === id);
  const findDest = (id) => db.dests.find((d) => d.id === id) ?? (() => { throw new Bad("没有这个目的地"); })();
  const newestFirst = (a, b) => b.timestamp - a.timestamp || (a.id < b.id ? 1 : a.id > b.id ? -1 : 0);
  const touchInbox = () => { db.inbox_ver++; };
  // Inbox.rev：收进新消息、已有的消息第一次进某个组时加 1；标已读、标未读、收藏、清理不动它。
  // 检查往 db.messages 里推消息时不用自己记：读 state 时看有没有没见过的「消息 id + 组」，有就加 1
  const revSeen = new Set();
  function inboxRev() {
    let fresh = false;
    for (const m of db.messages) {
      for (const g of m.groups.length ? m.groups : [""]) {
        const key = `${m.id}\n${g}`;
        if (!revSeen.has(key)) {
          revSeen.add(key);
          fresh = true;
        }
      }
    }
    if (fresh) db.inbox_rev++;
    return db.inbox_rev;
  }

  function monitor() {  // Monitor.status()
    const poll = db.settings.poll_sec;
    const groups = db.groups.map((g) => {
      const mine = Object.entries(db.stats).filter(([k]) => k.startsWith(g.id + "/")).map(([, v]) => v);
      return {...g, running: Boolean(g.running), forwarded: mine.reduce((n, s) => n + s.forwarded, 0),
        last: mine.map((s) => s.last).sort().at(-1) ?? "", poll_sec_effective: POLL_CHOICES.includes(g.poll_sec) ? g.poll_sec : poll};
    });
    const live = groups.filter((g) => g.running);
    return {running: live.length > 0, monitor: live.length ? "running" : "idle",
      watched: [...new Set((live.length ? live : groups).flatMap((g) => g.chats))].sort(), groups, activity: db.activity,
      poll_sec: poll, started: db.started, last_check: db.last_check, stats: db.stats};
  }

  const feedState = () => {  // App.feed_state()
    const {on, host, port} = db.settings.feed;
    return {on, address: `${host}:${port}`, running: on && !db.feed_error, error: db.feed_error};
  };

  function unread() {  // App.unread()：总未读和每个监控组的未读（没有的是 0）
    const left = db.messages.filter((m) => !m.read);
    return {all: left.length, ...Object.fromEntries(db.groups.map((g) => [g.id, left.filter((m) => m.groups.includes(g.id)).length]))};
  }

  // Inbox._items 的一项：记录 + 状态；投递结果看某个组只给这个组的和手动发的，同一目的地只留最新一次
  function item(m, group) {
    const by = new Map();
    for (const d of m.deliveries) if (!group || d.group_id === group || d.group_id === "manual") by.set(d.id, d);
    return structuredClone({...m, deliveries: [...by.values()]});
  }

  // App.channels_states：带视频号分享链接的，按下载任务说状态（进行中说成下载中）
  function channelsState(m) {
    const codes = m.links.filter((l) => l.kind === "channels").map((l) => l.url.split("/").pop());
    const states = codes.map((c) => db.channels.jobs.find((j) => j.id === c)?.state).filter(Boolean).map((s) => (s === "进行中" ? "下载中" : s));
    return ["要登录", "失败", "下载中", "排队", "已下载"].find((s) => states.includes(s)) ?? "";
  }

  function intArg(q, name, low, high) {  // weexporter_web.int_arg
    if (!(name in q)) return null;
    const v = /^-?\d+$/.test(q[name].trim()) ? Number(q[name]) : low - 1;
    if (v < low || v > high) throw new Bad(`${name} 不对（${low}–${high}）。`);
    return v;
  }

  function list(group, view, before, limit, chat) {  // Inbox.list：新的在前，同一秒的不切开
    if (!["unread", "all", "starred"].includes(view)) throw new Bad("视图只能是 unread / all / starred");
    const rows = db.messages.filter((m) => (!group || m.groups.includes(group)) && (!chat || m.chat.id === chat)
      && (view === "all" || (view === "unread" ? !m.read : m.starred)) && (before === null || m.timestamp < before)).sort(newestFirst);
    let page = rows.slice(0, limit), hasMore = rows.length > limit;
    if (hasMore && rows[limit].timestamp === rows[limit - 1].timestamp) {
      const last = rows[limit - 1].timestamp;
      page = page.concat(rows.slice(limit).filter((m) => m.timestamp === last));
      hasMore = rows.some((m) => m.timestamp < last);
    }
    return {items: page.map((m) => item(m, group)), has_more: hasMore};
  }

  // Inbox.groups_summary：「全部」和每个监控组（没收过消息的也在，按配置里的顺序）的最新一条、未读数；last 同 chats 的 last，没有消息是 null
  function groupsSummary() {
    const latest = (group) => {
      const m = db.messages.filter((x) => !group || x.groups.includes(group)).sort(newestFirst)[0];
      return m ? item(m, group) : null;
    };
    const counts = unread();
    return {all: {last: latest(null), unread: counts.all}, groups: db.groups.map((g) => ({id: g.id, last: latest(g.id), unread: counts[g.id] ?? 0}))};
  }

  // Inbox.chat_unread：这几个会话各自现在的未读数（不分组，所有组里的都算），没有未读的是 0
  const chatUnread = (chatIds) => Object.fromEntries([...new Set(chatIds)].map((c) => [c, db.messages.filter((m) => m.chat.id === c && !m.read).length]));
  // Inbox.chats_of：这些消息所在的会话（不在记录里的 id 跳过）
  const chatsOf = (ids) => db.messages.filter((m) => ids.includes(m.id)).map((m) => m.chat.id);

  function chats(group, unreadOnly) {  // Inbox.chats：按会话汇总，最新的在前（同一秒按会话 id）
    const groupsOf = new Map();  // 会话的消息所属的全部组（不按 group 筛），按第一次进组的先后
    for (const m of [...db.messages].sort((a, b) => a.timestamp - b.timestamp)) {
      const seen = groupsOf.get(m.chat.id) ?? [];
      for (const g of m.groups) if (!seen.includes(g)) seen.push(g);
      groupsOf.set(m.chat.id, seen);
    }
    const by = new Map();
    for (const m of db.messages.filter((x) => !group || x.groups.includes(group)).sort(newestFirst)) {
      const c = by.get(m.chat.id) ?? {last: m, unread: 0};
      c.unread += m.read ? 0 : 1;
      by.set(m.chat.id, c);
    }
    return [...by.entries()].filter(([, c]) => !unreadOnly || c.unread > 0)
      .sort(([a, x], [b, y]) => y.last.timestamp - x.last.timestamp || (a < b ? -1 : a > b ? 1 : 0))
      .map(([id, c]) => ({id, name: str(c.last.chat?.name) && c.last.chat.name ? c.last.chat.name : id,
        kind: str(c.last.chat?.kind) ? c.last.chat.kind : "", groups: [...groupsOf.get(id)], timestamp: c.last.timestamp,
        unread: c.unread, last: item(c.last, group)}));
  }

  const checkIds = (ids) => {
    if (!Array.isArray(ids) || !ids.every((i) => str(i) && i.length <= 200)) throw new Bad("消息 id 列表不对。");
  };
  const needOutbox = () => { if (db.outbox_error) throw new Bad(db.outbox_error); };

  // 提取历史的任务（Backfill._view 的样子）。每读一次 /api/backfill 往前走一步：扫描中 → 待确认，推送中 → 做完
  function step(job) {
    if (job.state === "scanning") {
      for (const c of job.chats) {
        c.name = db.sessions.find((s) => s.username === c.id)?.chat || c.id;
        c.count = db.messages.filter((m) => m.chat.id === c.id && m.timestamp >= (job.start_ts ?? 0)).length;
      }
      job.total = job.chats.reduce((n, c) => n + c.count, 0);
      job.state = "ready";
    } else if (job.state === "running") {
      job.queued = job.total;
      for (const c of job.chats) c.done_until = c.end_ts;
      job.state = "done";
      job.zip = `/Users/me/Downloads/${findGroup(job.group_id)?.name ?? "组"}-历史.zip`;
      if (job.then_run && findGroup(job.group_id)) findGroup(job.group_id).running = true;
    }
  }
  const activeJob = (gid) => db.jobs.find((j) => j.group_id === gid && ["scanning", "ready", "running"].includes(j.state));
  const mustJob = (body) => {
    needOutbox();
    if (!Number.isInteger(body.job) || body.job < 0 || body.job > 1e12) throw new Bad("请求格式不正确。");
    return db.jobs.find((j) => j.id === body.job) ?? (() => { throw new Bad("没有这个提取历史的任务，刷新一下。"); })();
  };

  // 微信里的消息（WeChatSource.query 给的结构化记录，旧的在前）：监控记录里的那些去掉收件箱的状态，加上只在微信里的历史。
  // chat 是会话名或微信号（同上游），keyword 只在正文里找；起止日期、类型不筛（假数据用不着）
  function wechatRows(chat, keyword) {
    const sess = db.sessions.find((s) => s.chat === chat || s.username === chat);
    return [...db.messages, ...db.history].filter((m) => (!chat || m.chat.id === (sess?.username ?? chat)) && (!keyword || m.text.includes(keyword)))
      .sort((a, b) => -newestFirst(a, b))
      .map(({read, starred, groups, deliveries, group, channels_state, ...r}) => structuredClone(r));
  }
  // wechat_records.assign_groups：同一会话里同一个人连着发、相邻两条不超过 120 秒的归成一组；没有发送人的（系统消息）各自一组
  function assignGroups(rows) {
    let last = null;
    for (const r of rows) {
      const sender = r.sender?.id || r.sender?.name || "", gap = r.timestamp - (last?.ts ?? 0);
      if (last && sender && last.chat === r.chat.id && last.sender === sender && gap >= 0 && gap <= 120) last = {...last, ts: r.timestamp, index: last.index + 1};
      else last = {chat: r.chat.id, sender, ts: r.timestamp, id: r.id, index: 0};
      r.group = {id: last.id, index: last.index};
    }
  }
  function query(body) {  // App.query 的校验
    const chat = body.chat || "", keyword = body.keyword || "";
    if (!str(chat) || !str(keyword) || chat.length > 200 || keyword.length > 100) throw new Bad("查询条件不正确。");
    if (chat.startsWith("-") || keyword.trim().startsWith("-")) throw new Bad("会话名和关键词不能以 - 开头。");
    for (const day of [body.start, body.end]) if (day && !(str(day) && /^\d{4}-\d{2}-\d{2}$/.test(day))) throw new Bad("日期格式应为 YYYY-MM-DD");
    return {chat, keyword: keyword.trim(), title: db.sessions.find((s) => s.chat === chat || s.username === chat)?.chat || chat || "全部会话"};
  }

  // wechat_contacts：目录里的一项（_entry：名字是备注、昵称、微信号里第一个有的；拼音跟着名字取备注的或昵称的两列，转小写）、分组字母（initial_of）、
  // 整个目录的排序（load：段、字母（# 最后）、全拼、名字）
  const KINDS = ["group", "official", "openim", "friend"];
  const initialOf = (pinyin, name) => [pinyin, name].map((s) => s.slice(0, 1)).find((ch) => /^[A-Za-z]$/.test(ch))?.toUpperCase() ?? "#";
  function contactEntry(c) {
    const [pinyin, abbr] = (c.remark ? [c.rqp, c.rpyi] : [c.qp, c.pyi]).map((s) => s.trim().toLowerCase());
    const name = c.remark || c.nick || c.id;
    return {id: c.id, name, remark: c.remark, nick: c.nick, alias: c.alias, kind: c.kind, initial: initialOf(pinyin, name), pinyin, abbr};
  }
  const cmp = (a, b) => (a < b ? -1 : a > b ? 1 : 0);
  const contactList = () => db.contacts.map(contactEntry).sort((a, b) => KINDS.indexOf(a.kind) - KINDS.indexOf(b.kind)
    || cmp(a.initial === "#", b.initial === "#") || cmp(a.initial, b.initial) || cmp(a.pinyin, b.pinyin) || cmp(a.name.toLowerCase(), b.name.toLowerCase()));
  // wechat_contacts.detail：名片字段；群另加总人数和前 40 个成员
  function contactCard(id) {
    const c = db.contacts.find((x) => x.id === id);
    if (!c) throw new Bad("没有这个联系人", 404);
    const {initial, pinyin, abbr, ...card} = contactEntry(c);
    card.signature = c.signature;
    if (c.kind === "group") {
      const all = db.members[id] ?? [];
      Object.assign(card, {count: all.length, members: all.slice(0, 40).map(([mid, name]) => ({id: mid, name}))});
    }
    return card;
  }

  function saveSettings(data) {  // Settings.save：给了的项盖上去，整体校验后才存
    const merged = {...db.settings, ...data, quiet: {...db.settings.quiet, ...(data.quiet ?? {})}, feed: {...db.settings.feed, ...(data.feed ?? {})}};
    if (!POLL_CHOICES.includes(merged.poll_sec)) throw new Bad("刷新间隔只能选 " + POLL_CHOICES.join("、") + " 秒");
    if (![7, 30, 90, 365, 0].includes(merged.retention_days)) throw new Bad("保留多久只能选 7、30、90、365 天，或 0（一直留）");
    for (const [k, label] of [["archive_dir", "存放位置"], ["channels_dir", "视频号存放位置"]]) {
      if (!str(merged[k]) || !/^(\/|~(\/|$))/.test(merged[k])) throw new Bad(`${label}要写绝对路径，或以 ~ 开头`);
    }
    for (const [k, label] of [["badge", "菜单栏未读数"], ["notify_errors", "出错通知"], ["launch_at_login", "开机自动启动"],
      ["auto_download_update", "自动下载更新"]]) if (typeof merged[k] !== "boolean") throw new Bad(`${label}只能开或关`);
    if (typeof merged.feed.on !== "boolean") throw new Bad("拉取口只能开或关");
    if (!Number.isInteger(merged.feed.port) || merged.feed.port < 1024 || merged.feed.port > 65535) throw new Bad("拉取口端口要在 1024–65535 之间");
    if (merged.feed.port === 8765 && ("feed" in data || merged.feed.on)) throw new Bad("拉取口端口不能和控制台的一样（8765），换一个");
    db.settings = merged;
    return merged;
  }

  /* ---------- 接口 ---------- */
  const GET = {
    state: () => ({setup: db.setup, monitor: monitor(), destinations: db.dests, archive_dir: db.settings.archive_dir.replace(/^~/, "/Users/me"),
      settings: db.settings, unread: unread().all, feed: feedState(), outbox_error: db.outbox_error, app: db.app,
      inbox_ver: db.inbox_ver, inbox_rev: inboxRev(), outbox_ver: db.outbox_ver, csrf: db.csrf}),
    setup: () => ({steps: db.steps, run: null, done: db.setup.done, attention: db.setup.attention, translocated: db.setup.translocated,
      app: db.app, wechat: db.wechat}),
    "setup-log": () => { throw new Bad("没有这次运行的记录", 404); },
    "setup-report": () => ({text: "微信监控转发 诊断报告（测试架）\n"}),
    me: () => db.me,
    // App.contacts / contact_card：联系人目录、名片（id 不对 400，不在目录里 404）
    contacts: () => ({contacts: contactList()}),
    contact: (q) => {
      const id = q.id ?? "";
      if (!id || id.length > 200 || /[\x00-\x1f\x7f]/.test(id)) throw new Bad("微信号不对。");
      return contactCard(id);
    },
    sessions: () => {
      const watched = new Set(db.groups.flatMap((g) => g.chats));
      return {sessions: db.sessions.map((s) => ({...s, watched: watched.has(s.username)}))};
    },
    channels: () => db.channels,
    settings: () => db.settings,
    inbox: (q) => {
      const limit = intArg(q, "limit", 1, 200);
      const page = list(q.group || null, q.view || "unread", intArg(q, "before", 0, 1e12), limit ?? 50, q.chat || null);
      for (const m of page.items) m.channels_state = channelsState(m);
      return {...page, unread: unread()};
    },
    "inbox-chats": (q) => ({chats: chats(q.group || null, q.unread === "1"), unread: unread()}),
    // App.inbox_groups：监控页左栏的「全部」和各组
    "inbox-groups": () => ({...groupsSummary(), unread: unread()}),
    // messages()：会话页读的聊天记录，旧的在前；offset 从最新一条往前数。按会话翻页时往前多取 20 条（GROUP_CONTEXT）分组、只回最后 limit 条，
    // 多取到了就是还有更早的；搜索结果不分组，取满 limit 条算还有。at（Unix 秒）：取到这一秒为止，回复多一个 focus（at 那一分钟里最后一条的下标，没有是 null）
    messages: (q) => {
      const num = (v) => (/^-?\d+$/.test(v) ? Number(v) : NaN);
      const offset = num(q.offset ?? "0"), limit = num(q.limit ?? "50");
      if (!(offset >= 0 && offset <= 1e6 && limit >= 1 && limit <= 500)) throw new Bad("offset、limit 不对（limit 1–500）。");
      const at = q.at ? num(q.at) : null;  // 空值同没给（parse_qs 丢掉空值）
      if (at !== null && !(at > 0 && at < 1e11)) throw new Bad("定位的时间不正确。");
      const {chat, keyword, title} = query(q);
      if (!chat && !keyword) throw new Bad("请先选择会话。");
      if (db.failOlder && offset > 0) throw new Bad("读微信消息超时了，再试一次。", 502);  // 检查里设 db.failOlder：往前翻页读不出来
      const extra = keyword ? 0 : 20;
      const all = wechatRows(chat, keyword).filter((m) => at === null || m.timestamp <= at);
      const rows = all.slice(Math.max(0, all.length - offset - limit - extra), Math.max(0, all.length - offset));
      if (extra) assignGroups(rows);
      const page = rows.slice(-limit);
      const out = {schema: "wechat-message/1", title, offset, count: page.length, has_more: extra ? rows.length > limit : rows.length === limit, messages: page};
      if (at !== null) {
        const i = page.findLastIndex((m) => Math.floor(m.timestamp / 60) === Math.floor(at / 60));
        out.focus = i < 0 ? null : i;
      }
      return out;
    },
    events: (q) => { intArg(q, "after", 0, 1e12); return {seq: 0, events: []}; },
    destinations: () => ({destinations: db.dests}),
    outbox: () => {
      if (db.outbox_error) throw new Bad(db.outbox_error, 500);
      return Object.fromEntries(db.dests.map((d) => [d.id, db.outbox[d.id] ?? {queued: 0, parked: [], last_sent: null, hold: null}]));
    },
    backfill: (q) => {
      if (db.outbox_error) throw new Bad(db.outbox_error, 500);
      if (!str(q.group) || !findGroup(q.group)) throw new Bad("这个监控组不存在了，刷新一下。");
      const job = db.jobs.filter((j) => j.group_id === q.group).at(-1) ?? null;
      if (job) step(job);
      return {job};
    },
    sources: () => [{id: "wechat-1a2b3c4d5e6f", name: "本机微信", state: "ready", detail: ""}],
  };

  const POST = {
    "setup-run": (b) => {
      if (!str(b.step) || !str(b.action)) throw new Bad("请求格式不正确。");
      return b.action === "open" ? {} : {run_id: "20261216-100000-" + b.step};
    },
    "image-key": () => ({source: "内存"}),
    export: (b) => {
      if (!["txt", "md", "json"].includes(b.format)) throw new Bad("导出格式无效。");
      const {chat, keyword, title} = query(b), count = wechatRows(chat, keyword).length;
      if (b.format === "json") return {saved: `/Users/me/Downloads/${title}-20261216.zip`, filename: `${title}-20261216.zip`, count, truncated: false};
      return {filename: `${title}-20261216.${b.format}`, content: `${title} 聊天记录\n共 ${count} 条\n`, count, truncated: false};
    },
    "export-links": (b) => {
      const {chat, title} = query(b);
      if (!chat) throw new Bad("先在左边选一个会话。");
      return {filename: `${title}-链接-20261216.md`, content: `# ${title} 的链接\n`, messages: wechatRows(chat, "").length, count: 2, unique: 2, before: 0};
    },
    "monitor-start": () => {
      if (!db.groups.some((g) => g.chats.length)) throw new Bad("先建一个监控组、加上会话。");
      for (const g of db.groups) g.running = g.chats.length > 0;
      return monitor();
    },
    "monitor-stop": () => {
      for (const g of db.groups) g.running = false;
      return monitor();
    },
    "group-save": (b) => {  // Monitor.save_group
      const old = b.id ? findGroup(b.id) : null;
      if (b.id && !old) throw new Bad("这个监控组不存在了，刷新一下。");
      const name = str(b.name) ? b.name.trim() : "";
      if (name.length < 1 || name.length > 30) throw new Bad("组名 1–30 个字。");
      if (db.groups.some((g) => g.name === name && g.id !== b.id)) throw new Bad("已经有同名的组了。");
      const chats = b.chats ?? [];
      if (!Array.isArray(chats) || !chats.every((c) => str(c) && c.length > 0 && c.length <= 200)) throw new Bad("会话列表不对。");
      if (!Array.isArray(b.destinations ?? [])) throw new Bad("目的地列表不对。");
      const types = b.types ?? [];
      if (!Array.isArray(types) || !types.every((x) => TYPE_FILTERS.includes(x))) throw new Bad("消息类型不对。");
      const poll = "poll_sec" in b ? b.poll_sec : old?.poll_sec ?? null;
      if (poll !== null && !POLL_CHOICES.includes(poll)) throw new Bad("刷新间隔只能选 " + POLL_CHOICES.join("、") + " 秒，或跟随全局。");
      const words = (v) => (v == null || v === "" ? [] : [...new Set((str(v) ? v.split(/[,，、\n]/) : v).map((w) => w.trim()).filter(Boolean))]);
      const group = {id: b.id || "g" + (db.groups.length + 1) + "n", name, source_id: old?.source_id ?? "wechat-1a2b3c4d5e6f",
        chats: [...new Set(chats)], destinations: [...new Set((b.destinations ?? []).filter((d) => db.dests.some((x) => x.id === d)))],
        types: [...new Set(types)], include: words(b.include), exclude: words(b.exclude), senders: words(b.senders),
        archive: b.archive !== false, channels: b.channels !== false, poll_sec: poll, notify: "notify" in b ? b.notify === true : Boolean(old?.notify),
        running: Boolean(old?.running)};
      db.groups = old ? db.groups.map((g) => (g.id === group.id ? group : g)) : [...db.groups, group];
      return {group, monitor: monitor()};
    },
    "group-delete": (b) => {  // App.delete_group：取消提取历史；收件箱忘掉这个组（只属于它、又没收藏的消息删掉）
      const id = String(b.id ?? "");
      const job = activeJob(id);
      if (job) job.state = "cancelled";
      db.groups = db.groups.filter((g) => g.id !== id);
      db.messages = db.messages.filter((m) => m.starred || !m.groups.includes(id) || m.groups.length > 1);
      for (const m of db.messages) {
        m.groups = m.groups.filter((g) => g !== id);
        m.deliveries = m.deliveries.filter((d) => d.group_id !== id);
      }
      touchInbox();
      return monitor();
    },
    "group-run": (b) => {  // Monitor.set_running
      const g = findGroup(String(b.id ?? ""));
      if (!g) throw new Bad("这个监控组不存在了，刷新一下。");
      if (b.running === true && !g.chats.length) throw new Bad("先给这个组加会话。");
      g.running = b.running === true;
      return monitor();
    },
    "archive-reveal": (b) => {
      const root = db.settings.archive_dir.replace(/^~/, "/Users/me"), g = findGroup(b.id);
      return {ok: true, path: g ? `${root}/${g.name}` : root};
    },
    "settings-save": (b) => ({...saveSettings(b), feed_state: feedState()}),
    "channels-add": (b) => {
      if (!str(b.text) || b.text.length > 8000) throw new Bad("请贴视频号分享链接。");
      const fresh = [...b.text.matchAll(/https?:\/\/weixin\.qq\.com\/sph\/(\w+)/g)].map((x) => x[1]);
      if (!fresh.length) throw new Bad("没找到视频号分享链接：在微信里点视频号的「分享 → 复制链接」，再贴进来。");
      db.channels.jobs.push(...fresh.map((id) => ({id, state: "排队", stage: "", done: 0, total: 0, error: "", folder: ""})));
      return {added: fresh.length};
    },
    "channels-reveal": () => ({ok: true}),
    "yuanbao-cookie": (b) => {
      if (!str(b.cookie) || b.cookie.length > 12000) throw new Bad("Cookie 不对。");
      db.channels.yuanbao = {logged_in: true, expired: false};
      return {logged_in: true};
    },
    "destination-add": (b) => {  // DestinationStore.add：回 {id} 加只显示一次的密钥、令牌
      const name = str(b.name) ? b.name.trim() : "";
      if (name.length < 1 || name.length > 60) throw new Bad("请填写目的地名称（1–60 字）");
      if (!["webhook", "qianshao", "weimporter", "pull"].includes(b.type)) throw new Bad("目的地类型无效");
      const content = ["weimporter", "pull"].includes(b.type) ? "records" : b.content;
      if (!["records", "links"].includes(content)) throw new Bad("内容模式无效");
      const url = str(b.url) ? b.url.trim() : "";
      if (b.type === "webhook" && !/^https?:\/\//.test(url)) throw new Bad("webhook 地址要以 http:// 或 https:// 开头");
      if (b.type === "weimporter" && !/^[\w-]{32,}$/.test(str(b.token) ? b.token.trim() : "")) throw new Bad("令牌要至少 32 位，只含字母、数字、下划线和短横线");
      if (b.type === "qianshao" && content !== "links") throw new Bad("前哨网关只支持发送文章链接");
      const id = "new" + (db.dests.length + 1);
      db.dests.push({id, name, type: b.type, url: b.type === "pull" ? "" : url.replace(/\/+$/, ""), content, created: stamp(T0), last: null});
      db.outbox[id] = {queued: 0, parked: [], last_sent: null, hold: null};
      if (b.type === "webhook") return {id, secret: "Zq8mF2vYx1-Lr0aT7pKcW3sNh5uEoB9d", note: "signing secret 只显示这一次，用于校验 X-Wechat-Signature"};
      if (b.type === "pull") return {id, token: "pull_T0k3n-9xQ2mV7bL4sN8dR1fH6jK3pW5zY0aC", note: "拉取令牌只显示这一次"};
      return {id};
    },
    "destination-delete": (b) => {
      const d = findDest(String(b.id ?? ""));
      db.dests = db.dests.filter((x) => x !== d);
      delete db.outbox[d.id];
      return {deleted: d.id};
    },
    "destination-test": (b) => {  // DestinationStore.test：发不出去 ok=false 带原因，不报错
      const d = findDest(String(b.id ?? ""));
      const result = d.type === "pull"
        ? {time: stamp(T0), ok: false, detail: "拉取口是接收端带拉取令牌来取，没有可以推的地址；在接收端取一次试试"}
        : d.last?.ok === false ? {time: stamp(T0), ok: false, detail: d.last.detail} : {time: stamp(T0), ok: true, detail: "测试批次已发出"};
      if (d.type !== "pull") d.last = result;
      return {id: d.id, name: d.name, ...result};
    },
    "inbox-read": (b) => {  // App.inbox_read
      const {ids, group, chat} = b;
      if (ids === undefined && group === undefined && chat === undefined) throw new Bad("要说清楚标哪些已读。");
      if (ids !== undefined && db.readFails) throw new Bad("服务出了点意外，请重试。", 500);  // 变体 read-fails：只有按 id 标的（看到即已读）失败
      if (ids !== undefined) checkIds(ids);
      if (group !== undefined && !str(group)) throw new Bad("监控组不对。");
      if (chat !== undefined && !str(chat)) throw new Bad("会话不对。");
      for (const m of db.messages) {
        if (group === "all" || (group && m.groups.includes(group)) || (chat && m.chat.id === chat) || ids?.includes(m.id)) m.read = true;
      }
      touchInbox();
      // chat_unread：碰到的会话各自现在的未读数；整组标的（group）碰到的会话太多，给空的
      const touched = group !== undefined ? {} : {...chatUnread(chatsOf(ids ?? [])), ...(chat !== undefined ? {[chat]: 0} : {})};
      return {unread: unread(), chat_unread: touched};
    },
    "inbox-unread": (b) => {  // App.inbox_unread
      checkIds(b.ids);
      for (const m of db.messages) if (b.ids.includes(m.id)) m.read = false;
      touchInbox();
      return {unread: unread(), chat_unread: chatUnread(chatsOf(b.ids))};
    },
    "inbox-star": (b) => {
      if (!str(b.id) || typeof b.on !== "boolean") throw new Bad("请求格式不正确。");
      const m = db.messages.find((x) => x.id === b.id);
      if (!m) throw new Bad("这条消息不在监控记录里");
      m.starred = b.on;
      touchInbox();
      return {ok: true};
    },
    "inbox-send": (b) => {  // App.inbox_send：结果记成这条对这个目的地的「手动发送」投递
      if (!str(b.id) || !str(b.dest)) throw new Bad("请求格式不正确。");
      const m = db.messages.find((x) => x.id === b.id);
      if (!m) throw new Bad("这条消息不在监控记录里");
      const d = findDest(b.dest);
      needOutbox();
      const r = d.type === "pull" ? {ok: true, detail: "已排进发件流，等对方来取", state: "queued"}
        : d.last?.ok === false ? {ok: false, detail: d.last.detail, state: "failed"} : {ok: true, detail: "已发出", state: "sent"};
      m.deliveries = [...m.deliveries.filter((x) => !(x.id === d.id && x.group_id === "manual")),
        {id: d.id, name: d.name, ok: r.ok, detail: r.detail, time: stamp(T0), group_id: "manual", state: r.state}];
      touchInbox();
      return {ok: r.ok, detail: r.detail, name: d.name};
    },
    "backfill-start": (b) => {  // Backfill.start：早于保留期的夹到保留期里（clamped_from 记原来要的）
      needOutbox();
      if (!str(b.group) || !str(b.start ?? "") || typeof (b.then_run ?? false) !== "boolean") throw new Bad("请求格式不正确。");
      let start = null;
      if (b.start) {
        if (!/^\d{4}-\d{2}-\d{2}$/.test(b.start)) throw new Bad("起始日期要写成 YYYY-MM-DD。");
        start = Date.parse(b.start + "T00:00:00+08:00") / 1000;
        if (start > T0) throw new Bad("起始日期不能晚于今天。");
      }
      const g = findGroup(b.group);
      if (!g) throw new Bad("这个监控组不存在了，刷新一下。");
      if (!g.chats.length) throw new Bad("先给这个组加会话。");
      if (activeJob(g.id)) throw new Bad("这个组正在提取历史");
      let clamped = null;
      const days = db.settings.retention_days;
      const keep = days ? Date.parse(tp(T0 - (days - 1) * 86400).date + "T00:00:00+08:00") / 1000 : 0;
      if (days && (start === null || start < keep)) [clamped, start] = [start === null ? "all" : b.start, keep];
      const job = {id: db.jobs.length + 1, group_id: g.id, state: "scanning", start_ts: start, then_run: Boolean(b.then_run),
        chats: g.chats.map((c) => ({id: c, name: "", end_ts: T0 + 1, count: null, done_until: start ?? 0, error: ""})),
        total: 0, queued: 0, zip: "", zip_error: "", error: "", eta_min: null, clamped_from: clamped};
      db.jobs.push(job);
      return {job};
    },
    "backfill-confirm": (b) => {
      const job = mustJob(b);
      if (job.state !== "ready") throw new Bad("扫描还没完成，或者这次提取已经结束了。");
      job.state = "running";
      return {job};
    },
    "backfill-cancel": (b) => {
      const job = mustJob(b);
      if (["scanning", "ready", "running"].includes(job.state)) job.state = "cancelled";
      return {job};
    },
    "outbox-retry": (b) => parked(b, true),
    "outbox-discard": (b) => parked(b, false),
    "outbox-retry-all": (b) => allParked(b, true),
    "outbox-discard-all": (b) => allParked(b, false),
    "destination-update-token": (b) => {
      if (!str(b.dest) || !str(b.token) || b.token.length > 512) throw new Bad("请求格式不正确。");
      const d = findDest(b.dest);
      if (d.type === "pull") throw new Bad("拉取口的令牌是这边生成的，用「换一个令牌」");
      if (d.type !== "webhook" && !b.token.trim()) throw new Bad("请填写令牌");
      if (d.type !== "webhook" && !/^[\w-]{32,}$/.test(b.token.trim())) throw new Bad("令牌要至少 32 位，只含字母、数字、下划线和短横线");
      return {ok: true};
    },
    "destination-rotate-token": (b) => {
      if (!str(b.dest)) throw new Bad("请求格式不正确。");
      if (findDest(b.dest).type !== "pull") throw new Bad("只有拉取口的令牌能换新的；别的目的地用「更新令牌」");
      return {token: "pull_N3wT0k3n-4hR8sL2vQ9xK1mB7cD5fG0jP6wZ3yA", note: "拉取令牌只显示这一次；旧令牌已经不能用了，接收端换上新的"};
    },
    // 自更新：假数据里已是最新，检查、下载、取消都回现状；「重启并更新」照没就绪时回 400
    "app-update-check": () => db.app,
    "app-update-start": (b) => {
      if (typeof (b.install ?? false) !== "boolean") throw new Bad("请求格式不正确。");
      return db.app;
    },
    "app-update-apply": () => { throw new Bad(db.app.update.error || "更新未完成，请稍后重试。"); },
    "app-update-cancel": () => db.app,
  };

  function parked(b, retry) {  // App.outbox_retry / outbox_discard
    needOutbox();
    if (!str(b.dest) || !str(b.batch) || b.batch.length > 128) throw new Bad("请求格式不正确。");
    const box = db.outbox[findDest(b.dest).id];
    if (!box?.parked.some((x) => x.batch_id === b.batch)) throw new Bad("这一批已经不在搁置里了，刷新一下。");
    box.parked = box.parked.filter((x) => x.batch_id !== b.batch);
    if (retry) box.queued++;
    db.outbox_ver++;
    return {ok: true};
  }
  function allParked(b, retry) {  // App.outbox_retry_all / outbox_discard_all：解除暂停
    needOutbox();
    if (!str(b.dest) || !b.dest || b.dest.length > 64) throw new Bad("请求格式不正确。");
    const box = db.outbox[findDest(b.dest).id];
    const batches = box.parked.length + (retry ? 0 : box.queued);
    Object.assign(box, {queued: retry ? box.queued + box.parked.length : 0, parked: [], hold: null});
    db.outbox_ver++;
    return {ok: true, batches};
  }

  /* ---------- 改写 fetch ---------- */
  const reply = (status, data) => new Response(JSON.stringify(data), {status, headers: {"Content-Type": "application/json; charset=utf-8"}});
  const answer = (fn) => {
    try {
      return reply(200, fn());
    } catch (e) {
      if (e instanceof Bad) return reply(e.status, {error: e.message});
      console.error("mock.js 出错：" + e.stack);
      return reply(500, {error: "服务出了点意外，请重试。"});
    }
  };
  const realFetch = window.fetch.bind(window);
  window.fetch = async (input, init = {}) => {
    const url = new URL(input instanceof Request ? input.url : String(input), location.href);
    if (url.origin !== location.origin || !url.pathname.startsWith("/api/") || url.pathname === "/api/media") return realFetch(input, init);
    // 和真请求一样，等到后面的任务里才回；没回来的时候 pending 不是 0（check.cjs 的 go() 等它连着两帧是 0）
    window.__mock.pending++;
    try {
      // db.delay 见变体 slow-older：给毫秒数；给一个 Promise 的，等检查自己放行（看到即已读那批「停下之前发出、停下之后才回来」）
      const wait = db.delay?.(url) ?? 0;
      await (typeof wait === "number" ? new Promise((resolve) => setTimeout(resolve, wait)) : wait);
      return respond(url, init);
    } finally {
      window.__mock.pending--;
    }
  };
  function respond(url, init) {
    const name = url.pathname.slice("/api/".length);
    if ((init.method ?? "GET").toUpperCase() === "POST") {  // route_post：令牌、动作、正文依次查
      const headers = new Headers(init.headers);
      let body;
      try { body = JSON.parse(init.body); } catch { body = undefined; }
      window.__calls.push({path: url.pathname, body});
      if (headers.get("X-Console-Token") !== db.csrf) return reply(403, {error: "请在本机控制台内操作。"});
      if (!Object.hasOwn(POST, name)) {
        console.error(`mock.js：没有这个 POST 动作 ${url.pathname}`);
        return reply(404, {error: "操作不存在。"});
      }
      if (headers.get("Content-Type") !== "application/json" || !body || typeof body !== "object" || Array.isArray(body)) {
        return reply(400, {error: "请求格式不正确。"});
      }
      return answer(() => POST[name](body));
    }
    gets[name] = (gets[name] ?? 0) + 1;
    (queries[name] ??= []).push(Object.fromEntries(url.searchParams));
    if (!Object.hasOwn(GET, name)) {
      console.error(`mock.js：没有假接口 GET ${url.pathname}`);
      return reply(404, {error: "页面不存在。"});
    }
    return answer(() => GET[name](Object.fromEntries(url.searchParams)));
  }
})();
