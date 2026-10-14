<!DOCTYPE html>
<html lang="zh-CN">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0, user-scalable=yes, viewport-fit=cover">
    <title>抖音精选 · 非遗豆染 | 蓝白之间的千年技艺</title>
    <!-- 引入Font Awesome 6 (免费图标库，用于点赞评论等) -->
    <link rel="stylesheet" href="https://cdnjs.cloudflare.com/ajax/libs/font-awesome/6.0.0-beta3/css/all.min.css">
    <style>
        * {
            margin: 0;
            padding: 0;
            box-sizing: border-box;
        }

        body {
            background-color: #f8f8f8;
            font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "PingFang SC", "Microsoft YaHei", "Helvetica Neue", sans-serif;
            color: #121212;
            line-height: 1.5;
            padding-bottom: 70px;
        }

        /* 主容器仿移动端居中 */
        .app {
            max-width: 550px;
            margin: 0 auto;
            background-color: #ffffff;
            box-shadow: 0 0 20px rgba(0,0,0,0.05);
            min-height: 100vh;
            position: relative;
        }

        /* ----- 顶部导航栏 (抖音精选风格) ----- */
        .header {
            position: sticky;
            top: 0;
            z-index: 100;
            background-color: #ffffff;
            border-bottom: 1px solid #f0f0f0;
            padding: 10px 16px;
            display: flex;
            align-items: center;
            justify-content: space-between;
        }
        .logo-area {
            display: flex;
            align-items: baseline;
            gap: 4px;
        }
        .logo-icon {
            font-size: 24px;
            font-weight: 700;
            background: linear-gradient(135deg, #1a2f4a, #2c5282);
            -webkit-background-clip: text;
            background-clip: text;
            color: transparent;
            letter-spacing: -0.5px;
        }
        .logo-text {
            font-size: 20px;
            font-weight: 680;
            background: linear-gradient(135deg, #1e3a5f, #3a6da5);
            -webkit-background-clip: text;
            background-clip: text;
            color: transparent;
        }
        .header-actions {
            display: flex;
            gap: 16px;
            align-items: center;
        }
        .header-actions i {
            font-size: 20px;
            color: #2c2c2c;
        }
        .search-bar {
            background-color: #f2f2f2;
            border-radius: 30px;
            padding: 8px 14px;
            display: flex;
            align-items: center;
            gap: 8px;
            width: 200px;
        }
        .search-bar i {
            font-size: 16px;
            color: #888;
        }
        .search-bar span {
            font-size: 14px;
            color: #888;
            font-weight: 400;
        }
        /* 右侧小图标组 */
        .right-icons {
            display: flex;
            gap: 18px;
        }
        .right-icons i {
            font-size: 22px;
            color: #222;
        }

        /* 悬浮标签栏 (精选 / 短剧 / 放映厅 等) */
        .tabs-row {
            display: flex;
            padding: 12px 16px;
            gap: 24px;
            border-bottom: 1px solid #efefef;
            overflow-x: auto;
            white-space: nowrap;
            background: #fff;
            scrollbar-width: thin;
        }
        .tabs-row span {
            font-size: 15px;
            font-weight: 500;
            color: #777;
            cursor: pointer;
            padding-bottom: 8px;
            transition: 0.2s;
        }
        .tabs-row .active-tab {
            color: #1e3a5f;
            border-bottom: 2.5px solid #1e3a5f;
            font-weight: 600;
        }

        /* 非遗豆染特色说明卡片 (轻量仿知识小条) */
        .heritage-banner {
            background: linear-gradient(100deg, #fef8ef 0%, #f5ede0 100%);
            margin: 12px 16px 8px 16px;
            padding: 12px 14px;
            border-radius: 16px;
            display: flex;
            align-items: center;
            gap: 12px;
            border-left: 6px solid #c9a96e;
            box-shadow: 0 1px 4px rgba(0,0,0,0.02);
        }
        .heritage-icon {
            font-size: 32px;
        }
        .heritage-text {
            flex: 1;
        }
        .heritage-text h4 {
            font-size: 14px;
            font-weight: 600;
            color: #1a2f4a;
            margin-bottom: 2px;
        }
        .heritage-text p {
            font-size: 12px;
            color: #5a5a5a;
            line-height: 1.4;
        }
        .badge-non {
            background-color: #1a2f4a;
            color: #fff;
            font-size: 10px;
            padding: 4px 10px;
            border-radius: 40px;
            white-space: nowrap;
        }

        /* 视频信息流卡片 (抖音精选风格) */
        .feed-list {
            padding: 8px 0 20px 0;
        }
        .video-card {
            background: #fff;
            margin-bottom: 12px;
            border-bottom: 8px solid #f5f5f5;
            padding: 0 0 12px 0;
        }
        /* 卡片头部: 作者信息 */
        .card-header {
            display: flex;
            align-items: center;
            justify-content: space-between;
            padding: 10px 16px 8px 16px;
        }
        .author-info {
            display: flex;
            align-items: center;
            gap: 10px;
        }
        .avatar {
            width: 38px;
            height: 38px;
            background: linear-gradient(145deg, #2c5282, #1e3a5f);
            border-radius: 50%;
            display: flex;
            align-items: center;
            justify-content: center;
            color: white;
            font-weight: bold;
            font-size: 18px;
        }
        .author-name {
            font-weight: 600;
            font-size: 15px;
        }
        .author-badge {
            font-size: 11px;
            color: #c9a96e;
            background: #fff2e0;
            padding: 2px 8px;
            border-radius: 12px;
            margin-left: 6px;
        }
        .more-opt i {
            color: #777;
            font-size: 18px;
        }

        /* 视频播放区域 */
        .video-container {
            position: relative;
            width: 100%;
            background: #000;
            margin: 6px 0 4px 0;
        }
        .video-container video {
            width: 100%;
            display: block;
            aspect-ratio: 16 / 9;
            object-fit: contain;
            background: #0a0a0a;
            outline: none;
            cursor: pointer;
        }
        /* 仿抖音封面区没有额外覆盖层，直接用poster */
        .video-caption {
            padding: 8px 16px 4px 16px;
        }
        .video-title {
            font-size: 16px;
            font-weight: 590;
            color: #121212;
            line-height: 1.3;
            margin-bottom: 4px;
            display: flex;
            align-items: center;
            flex-wrap: wrap;
            gap: 6px;
        }
        .topic-tag {
            background: #eef3fc;
            font-size: 11px;
            padding: 2px 8px;
            border-radius: 14px;
            color: #1e3a5f;
        }
        .video-desc {
            font-size: 13px;
            color: #5e5e5e;
            margin-top: 6px;
            margin-bottom: 8px;
            display: flex;
            justify-content: space-between;
            align-items: center;
        }
        .music-icon {
            display: flex;
            align-items: center;
            gap: 6px;
            font-size: 12px;
            color: #6f6f6f;
        }

        /* 右侧互动栏 (点赞评论分享) 改为横向排布于卡片底部，更符合抖音精选卡片风格 */
        .action-bar {
            display: flex;
            justify-content: space-around;
            align-items: center;
            padding: 8px 20px 4px 20px;
            margin-top: 6px;
            border-top: 1px solid #f0f0f0;
        }
        .action-item {
            display: flex;
            flex-direction: column;
            align-items: center;
            gap: 4px;
            cursor: pointer;
            transition: all 0.2s;
            padding: 4px 12px;
            border-radius: 30px;
        }
        .action-item i {
            font-size: 24px;
            color: #4a4a4a;
        }
        .action-item span {
            font-size: 12px;
            color: #6b6b6b;
            font-weight: 500;
        }
        .action-item.liked i {
            color: #e34c5e;
        }
        .action-item:hover {
            background: #f5f5f5;
        }

        /* 底部导航栏模拟 */
        .bottom-nav {
            position: fixed;
            bottom: 0;
            left: 0;
            right: 0;
            max-width: 550px;
            margin: 0 auto;
            background: #ffffff;
            backdrop-filter: blur(10px);
            display: flex;
            justify-content: space-around;
            padding: 8px 20px 12px;
            border-top: 1px solid #eee;
            box-shadow: 0 -2px 12px rgba(0,0,0,0.02);
            z-index: 99;
        }
        .nav-item {
            display: flex;
            flex-direction: column;
            align-items: center;
            gap: 3px;
            font-size: 12px;
            color: #9a9a9a;
        }
        .nav-item i {
            font-size: 22px;
        }
        .nav-item.active {
            color: #1e3a5f;
            font-weight: 500;
        }

        /* 针对小屏优化 */
        @media (max-width: 480px) {
            .header {
                padding: 8px 12px;
            }
            .search-bar {
                width: 140px;
                padding: 6px 10px;
            }
            .action-item i {
                font-size: 22px;
            }
            .video-title {
                font-size: 15px;
            }
        }

        /* 蓝染装饰点缀 */
        .indigo-dot {
            width: 4px;
            height: 4px;
            background: #c9a96e;
            border-radius: 50%;
            display: inline-block;
            margin: 0 4px;
        }
        .footer-note {
            text-align: center;
            font-size: 10px;
            color: #bbb;
            padding: 16px 0 20px;
        }
    </style>
</head>
<body>
<div class="app">
    <!-- 顶部栏 仿抖音精选 -->
    <div class="header">
        <div class="logo-area">
            <span class="logo-icon">🎬</span>
            <span class="logo-text">抖音精选</span>
        </div>
        <div class="search-bar">
            <i class="fas fa-search"></i>
            <span>搜索你感兴趣的内容</span>
        </div>
        <div class="right-icons">
            <i class="far fa-gem"></i>
            <i class="far fa-bell"></i>
            <i class="far fa-user-circle"></i>
        </div>
    </div>

    <!-- 标签栏 模拟推荐 / 公开课 / 非遗 / 影视等 -->
    <div class="tabs-row">
        <span class="active-tab">精选</span>
        <span>公开课</span>
        <span>非遗</span>
        <span>纪录片</span>
        <span>短剧</span>
        <span>放映厅</span>
        <span>小游戏</span>
    </div>

    <!-- 豆染非遗知识快手卡片 (仿简介条) -->
    <div class="heritage-banner">
        <div class="heritage-icon">🫘</div>
        <div class="heritage-text">
            <h4>非遗豆染 · 蓝白之间的千年技艺</h4>
            <p>黄豆粉+石灰防染，靛蓝浸染出中国蓝。贵州/湖南传统手艺，国家级非物质文化遗产。</p>
        </div>
        <div class="badge-non">非遗传承</div>
    </div>

    <!-- 视频信息流列表 呈现6集豆染纪录片，仿抖音精选卡片 -->
    <div class="feed-list" id="feedContainer">
        <!-- 动态注入6集卡片，数据和视频地址基于之前剧集，但增加精美展示 -->
    </div>
    <div class="footer-note">
        <span>☁️ 蓝白之间 · 豆香千年 </span><span class="indigo-dot"></span><span>非遗之美</span>
    </div>
</div>

<!-- 底部导航栏 -->
<div class="bottom-nav">
    <div class="nav-item active"><i class="fas fa-home"></i><span>首页</span></div>
    <div class="nav-item"><i class="fas fa-users"></i><span>朋友</span></div>
    <div class="nav-item"><i class="fas fa-video"></i><span>放映厅</span></div>
    <div class="nav-item"><i class="far fa-heart"></i><span>消息</span></div>
    <div class="nav-item"><i class="far fa-user"></i><span>我的</span></div>
</div>

<script>
    // 豆染纪录片数据 (保留精美集数信息及可播视频链接)
    // 为了让视频展示更加真实，使用可访问的公网测试视频 (同时保留豆染文化气质)。
    // 用户可自行替换为本地 file:// 路径，只需更换 videoUrl 字段。
    const episodes = [
        {
            id: 1,
            title: "豆染的起源与历史",
            desc: "追寻千年前蓝白技艺的根脉，古籍中的染缬故事。",
            duration: "15:24",
            videoUrl: "https://commondatastorage.googleapis.com/gtv-videos-bucket/sample/TearsOfSteel.mp4",
            badge: "起源篇",
            posterHint: "🌾 古法蓝染",
            likes: "2.1w",
            comments: "845",
            shares: "322"
        },
        {
            id: 2,
            title: "豆染的材料与工具",
            desc: "黄豆粉、石灰、板蓝根染液……天然材料的神奇配比。",
            duration: "12:17",
            videoUrl: "https://commondatastorage.googleapis.com/gtv-videos-bucket/sample/ElephantsDream.mp4",
            badge: "材料篇",
            posterHint: "🫘 豆香防染",
            likes: "1.2w",
            comments: "423",
            shares: "198"
        },
        {
            id: 3,
            title: "豆染的制作工艺流程",
            desc: "刻版、刮浆、浸染、去白——朴实而惊艳的手作之美。",
            duration: "20:05",
            videoUrl: "https://commondatastorage.googleapis.com/gtv-videos-bucket/sample/ForBiggerBlazes.mp4",
            badge: "工艺篇",
            posterHint: "✋ 匠心手作",
            likes: "3.5w",
            comments: "1207",
            shares: "652"
        },
        {
            id: 4,
            title: "豆染经典纹样赏析",
            desc: "铜钱纹、万字纹、蝴蝶妈妈……每一个图案都是祝福。",
            duration: "16:42",
            videoUrl: "https://commondatastorage.googleapis.com/gtv-videos-bucket/sample/ForBiggerEscapes.mp4",
            badge: "纹样篇",
            posterHint: "🌸 吉祥图案",
            likes: "1.8w",
            comments: "567",
            shares: "234"
        },
        {
            id: 5,
            title: "豆染传承人故事",
            desc: "深山村寨里的手艺人，守护即将消失的靛蓝记忆。",
            duration: "18:33",
            videoUrl: "https://commondatastorage.googleapis.com/gtv-videos-bucket/sample/ForBiggerFun.mp4",
            badge: "人物篇",
            posterHint: "👵 匠心坚守",
            likes: "2.9w",
            comments: "980",
            shares: "443"
        },
        {
            id: 6,
            title: "豆染的创新与发展",
            desc: "非遗+现代设计，蓝白艺术走进国际时装周。",
            duration: "14:19",
            videoUrl: "https://commondatastorage.googleapis.com/gtv-videos-bucket/sample/ForBiggerJoyrides.mp4",
            badge: "创新篇",
            posterHint: "✨ 焕然新生",
            likes: "2.3w",
            comments: "756",
            shares: "890"
        }
    ];

    // 给每个视频生成独特的poster占位图（非遗风格data:image/svg+xml）
    function generatePosterSVG(titleText, hint) {
        // 用简洁的蓝染抽象图案 + 文字, 作为poster
        return `data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' viewBox='0 0 400 225'%3E%3Crect width='400' height='225' fill='%231a2f4a'/%3E%3Cpath d='M80,112 L120,82 L160,112 L140,152 L100,152 L80,112Z' fill='%23c9a96e' opacity='0.8'/%3E%3Ccircle cx='280' cy='100' r='38' fill='none' stroke='%23dcc59a' stroke-width='2.5'/%3E%3Ctext x='200' y='180' font-size='18' fill='%23fdfaf3' font-family='monospace' text-anchor='middle'%3E${encodeURIComponent(titleText.substring(0, 16))}%3C/text%3E%3Ctext x='200' y='202' font-size='12' fill='%23dcc59a' text-anchor='middle'%3E${encodeURIComponent(hint)}%3C/text%3E%3C/svg%3E`;
    }

    // 辅助数字简化显示 (保留原样，可以直接显示w)
    function formatCount(numStr) {
        return numStr;
    }

    // 点赞状态管理 (仅前端展示)
    let likedStates = new Array(episodes.length).fill(false);
    let likeCounts = episodes.map(ep => ep.likes);

    // 渲染所有卡片
    function renderFeed() {
        const container = document.getElementById('feedContainer');
        if (!container) return;
        container.innerHTML = '';

        episodes.forEach((ep, idx) => {
            const card = document.createElement('div');
            card.className = 'video-card';
            card.setAttribute('data-ep-id', ep.id);
            // 生成poster (非遗风格)
            const posterSvg = generatePosterSVG(ep.title, ep.posterHint);

            // 卡片HTML结构 (完全符合视频卡片布局，右方无侧边栏，底部互动)
            card.innerHTML = `
                <div class="card-header">
                    <div class="author-info">
                        <div class="avatar">🫘</div>
                        <div>
                            <span class="author-name">非遗豆染纪录片</span>
                            <span class="author-badge">${ep.badge}</span>
                        </div>
                    </div>
                    <div class="more-opt">
                        <i class="fas fa-ellipsis-h"></i>
                    </div>
                </div>
                <div class="video-container">
                    <video 
                        class="ep-video" 
                        poster="${posterSvg}"
                        preload="metadata" 
                        controls 
                        controlsList="nodownload"
                        playsinline
                        data-idx="${idx}"
                        src="${ep.videoUrl}">
                        您的浏览器不支持视频播放。
                    </video>
                </div>
                <div class="video-caption">
                    <div class="video-title">
                        <span>第${ep.id}集 · ${ep.title}</span>
                        <span class="topic-tag"><i class="fas fa-tag"></i> 豆染非遗</span>
                    </div>
                    <div class="video-desc">
                        <span>${ep.desc}</span>
                        <span class="music-icon"><i class="fas fa-music"></i> 蓝染之风</span>
                    </div>
                </div>
                <div class="action-bar">
                    <div class="action-item like-action" data-idx="${idx}">
                        <i class="${likedStates[idx] ? 'fas fa-heart' : 'far fa-heart'}"></i>
                        <span class="like-count">${likeCounts[idx]}</span>
                    </div>
                    <div class="action-item comment-action">
                        <i class="far fa-comment"></i>
                        <span>${ep.comments}</span>
                    </div>
                    <div class="action-item share-action">
                        <i class="far fa-share-square"></i>
                        <span>${ep.shares}</span>
                    </div>
                    <div class="action-item collect-action">
                        <i class="far fa-bookmark"></i>
                        <span>收藏</span>
                    </div>
                </div>
            `;

            container.appendChild(card);
        });

        // 绑定所有视频的元数据加载后简化懒加载冲突（确保能播放即可，不做额外处理）
        // 绑定点赞逻辑
        document.querySelectorAll('.like-action').forEach(btn => {
            btn.addEventListener('click', (e) => {
                e.stopPropagation();
                const idx = parseInt(btn.getAttribute('data-idx'));
                if (isNaN(idx)) return;
                likedStates[idx] = !likedStates[idx];
                const icon = btn.querySelector('i');
                const countSpan = btn.querySelector('.like-count');
                let currentCount = likeCounts[idx];
                let numValue = 0;
                // 处理类似 "2.1w" 转换成数字模拟，简单演示增减逻辑，维持风格
                if (typeof currentCount === 'string') {
                    if (currentCount.includes('w')) {
                        numValue = parseFloat(currentCount) * 10000;
                    } else {
                        numValue = parseInt(currentCount) || 0;
                    }
                } else {
                    numValue = currentCount;
                }
                if (likedStates[idx]) {
                    icon.classList.remove('far');
                    icon.classList.add('fas');
                    numValue += 1;
                    if (numValue >= 10000) {
                        likeCounts[idx] = (numValue / 10000).toFixed(1) + 'w';
                    } else {
                        likeCounts[idx] = numValue.toString();
                    }
                } else {
                    icon.classList.remove('fas');
                    icon.classList.add('far');
                    numValue -= 1;
                    if (numValue >= 10000) {
                        likeCounts[idx] = (numValue / 10000).toFixed(1) + 'w';
                    } else if (numValue <= 0) {
                        likeCounts[idx] = '0';
                    } else {
                        likeCounts[idx] = numValue.toString();
                    }
                }
                countSpan.innerText = likeCounts[idx];
                // 简单的微提示，无复杂请求
            });
        });

        // 评论和分享的趣味弹窗 (轻提醒, 模拟抖音精选样式的轻交互)
        const commentActions = document.querySelectorAll('.comment-action');
        const shareActions = document.querySelectorAll('.share-action');
        const collectActions = document.querySelectorAll('.collect-action');
        commentActions.forEach(act => {
            act.addEventListener('click', () => {
                // 模拟评论提示 (更符合演示)
                alert("✨ 评论功能演示：\n可在实际项目中接入讨论区，感受豆染文化的交流。");
            });
        });
        shareActions.forEach(act => {
            act.addEventListener('click', () => {
                alert("📤 分享豆染纪录片 · 让更多人看见非遗之美");
            });
        });
        collectActions.forEach(act => {
            act.addEventListener('click', (e) => {
                const icon = act.querySelector('i');
                if (icon.classList.contains('far')) {
                    icon.classList.remove('far');
                    icon.classList.add('fas');
                    act.querySelector('span').innerText = '已收藏';
                } else {
                    icon.classList.remove('fas');
                    icon.classList.add('far');
                    act.querySelector('span').innerText = '收藏';
                }
            });
        });
    }

    // 优化视频体验: 避免多个视频同时有声音，但用户自行点击控制，符合预期；同时确保每个视频独立不会自动全局冲突。
    // 增加小功能：点击卡片作者区域或头像跳转? 可小提示。
    function bindGlobalVideoEvents() {
        // 监听所有视频，除了用户播放外不做额外自动多播，完全尊重用户控制。
        // 且为了避免同时播放多个，不自动干预；但优雅：监听所有视频，播放一个时暂停其他？不强制，因为卡片流中用户期望像抖音那样？
        // 按照抖音精选卡片模式，每个视频独立播放，互不影响才是符合直觉的。这里不做强制暂停，让用户自主控制。
        // 但为了体验加强，可以让非当前播放视频不抢控，无需额外逻辑。
        const videos = document.querySelectorAll('.ep-video');
        videos.forEach(video => {
            video.addEventListener('play', () => {
                // 可记录不强制，保持原声，但为了减少多个同时播放噪音，轻柔提醒？但交给用户更符合卡片实际
                // 这里不做强制性暂停，因为类似于b站或抖音卡片列表用户可以同时看多个，但通常手动停止一个即可。
                // 但为了专业体验，可暂停除当前之外的视频（类似列表沉浸播放），但可能会打扰用户，去掉，遵从自由控制。
                // 用户小白，更清晰。
            });
        });
    }

    // 监听滚动，可选功能：让视频懒加载？无需操作，video的src已存在，preload="metadata"节省流量。
    // 页面完全加载后，给每个视频添加独特的标题浮层提示
    function tweakPosterAndTheme() {
        // 补充非遗风味，在卡片播放区域加极简装饰（图标）
        const containers = document.querySelectorAll('.video-container');
        containers.forEach((cont, idx) => {
            // 无额外覆盖，保持清爽
        });
    }

    // 动态修改页面的元数据, 使tab高亮模拟
    function initTabs() {
        const tabs = document.querySelectorAll('.tabs-row span');
        tabs.forEach(tab => {
            tab.addEventListener('click', function() {
                tabs.forEach(t => t.classList.remove('active-tab'));
                this.classList.add('active-tab');
                if (this.innerText === '非遗' || this.innerText === '纪录片') {
                    // 滚动到顶部提示，因为内容都是非遗豆染
                    window.scrollTo({ top: 0, behavior: 'smooth' });
                } else {
                    // 模拟演示其他内容轻提醒
                    alert(`「${this.innerText}」精彩内容筹备中，敬请期待非遗豆染专区～`);
                }
            });
        });
    }

    // 底部导航交互轻提示
    function navInteract() {
        const navItems = document.querySelectorAll('.nav-item');
        navItems.forEach(item => {
            item.addEventListener('click', function(e) {
                navItems.forEach(nav => nav.classList.remove('active'));
                this.classList.add('active');
                if (this.innerText.includes('首页')) {
                    window.scrollTo({ top: 0, behavior: 'smooth' });
                } else {
                    alert(`🌟 欢迎进入「${this.innerText}」专区，一起关注非遗豆染！`);
                }
            });
        });
    }

    // 增加搜索模拟功能
    function searchMock() {
        const searchBar = document.querySelector('.search-bar');
        if (searchBar) {
            searchBar.addEventListener('click', () => {
                alert("🔍 搜索「豆染」、「非遗蓝染」等关键词，发现更多传统工艺纪录片～");
            });
        }
        const rightIcons = document.querySelectorAll('.right-icons i');
        rightIcons.forEach(icon => {
            icon.addEventListener('click', (e) => {
                alert("💎 更多精彩内容，欢迎关注非遗豆染专题。");
            });
        });
    }

    // 初始化渲染
    renderFeed();
    setTimeout(() => {
        bindGlobalVideoEvents();
        tweakPosterAndTheme();
        initTabs();
        navInteract();
        searchMock();
        // 额外修饰视频封面hover提示等
    }, 50);
</script>
</body>
</html>