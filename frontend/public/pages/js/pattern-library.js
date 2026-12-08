/* 素染新章 · 商业级纹样库：数据库驱动查询、筛选、详情与授权咨询 */
(function () {
    'use strict';

    var currentScript = document.currentScript;
    var scriptURL = currentScript ? new URL(currentScript.src, location.href) : new URL(location.href);
    var PAGE_BASE = new URL('../', scriptURL).href;
    var LIMIT_DEFAULT = 24;
    var API_READY = null;
    var requestSeq = 0;
    var listAbort = null;
    var searchTimer = null;
    var retryTimer = null;      // 429 退避重试定时器
    var detailSeq = 0;
    var detailAbort = null;
    var lastFocused = null;

    // 筛选状态 → URL。★ 键名一律加 pl_ 前缀：
    // `page` 已被 SPA 的 ?page=patterns 直达路由占用，绝不能复用，
    // 否则「分享一个筛好的白族纹样链接」会把页面直接送到错误的标签页。
    var URL_KEYS = {
        q: 'pl_q', ethnicity: 'pl_eth', category: 'pl_cat', craft: 'pl_craft',
        copyright: 'pl_rights', sort: 'pl_sort', page: 'pl_page', limit: 'pl_size'
    };
    var SORTS = ['default', 'newest', 'oldest', 'name'];
    var SIZES = [24, 48];
    var urlSync = { enabled: false, suppress: false };

    var ETHNIC_DIR = {
        '布依族': 'buyizu', '苗族': 'miaozu', '侗族': 'dongzu', '水族': 'shuizu',
        '土家族': 'tujia', '瑶族': 'yaozu', '彝族': 'yizu', '仡佬族': 'gelaozu',
        '壮族': 'zhuangzu', '白族': 'baizu', '回族': 'huizu', '汉族': 'hanzu'
    };

    var state = {
        q: '', ethnicity: '', category: '', craft: '', copyright: '',
        sort: 'default', page: 1, limit: LIMIT_DEFAULT,
        total: 0, loading: false, loaded: false, ready: false,
        items: [], facets: null, offline: false,
        // 分面是否需要重算：只在离散筛选变化时置脏，输入防抖不触发。
        facetsDirty: true
    };

    function $(id) { return document.getElementById(id); }
    function esc(value) {
        return String(value == null ? '' : value)
            .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
            .replace(/"/g, '&quot;').replace(/'/g, '&#39;');
    }
    function safeURL(value) {
        var text = String(value || '').trim();
        if (/^https?:\/\//i.test(text)) return text;
        if (/^\/[^\/]/.test(text)) return text;
        return '';
    }
    function pageAsset(path) { return new URL(path, PAGE_BASE).href; }
    function apiPath(path) { return (typeof window.apiUrl === 'function') ? window.apiUrl(path) : path; }

    // ---------- 命中高亮 ----------
    // ★ 顺序必须是「先转义、再高亮」：如果先拼 <mark> 再 esc()，标签本身会被
    //   转义成 &lt;mark&gt;，用户看到一堆尖括号；反过来先 esc 再替换才安全，
    //   因为此时文本里不可能残留可执行标签。正则里的特殊字符也要转义，
    //   否则用户输入 `.*` 会变成通配、输入 `(` 会抛 SyntaxError。
    function hitTokens() {
        return String(state.q || '').split(/\s+/).filter(Boolean).slice(0, 6);
    }
    function mark(value) {
        var safe = esc(value);
        var tokens = hitTokens();
        if (!tokens.length || !safe) return safe;
        tokens.forEach(function (token) {
            var needle = esc(token).replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
            if (!needle) return;
            try {
                safe = safe.replace(new RegExp(needle, 'gi'),
                    function (m) { return '<mark class="pl-hit">' + m + '</mark>'; });
            } catch (e) { /* 非法正则直接跳过高亮，不影响渲染 */ }
        });
        return safe;
    }

    // 拼音命中：字面上找不到拉丁串时，用一个小标记说明「为什么它在结果里」。
    // 否则用户敲 taiyangwen 看到「芒纹（太阳纹）」会以为检索坏了。
    function pinyinHit(item) {
        var py = String(item.pinyin || '').toLowerCase();
        var tokens = hitTokens();
        if (!py || !tokens.length) return false;
        var name = String(item.name || '').toLowerCase();
        for (var i = 0; i < tokens.length; i++) {
            var t = String(tokens[i]).toLowerCase();
            if (name.indexOf(t) >= 0) return false;   // 已有字符级高亮
            if (py.indexOf(t) < 0) return false;      // 有一个词不是拼音命中
        }
        return true;
    }
    function ensureAPI() {
        if (!API_READY) {
            API_READY = (typeof window.resolveApiBase === 'function')
                ? window.resolveApiBase().catch(function () { return null; })
                : Promise.resolve(null);
        }
        return API_READY;
    }
    function readJSON(response) {
        if (typeof window.readJsonResponse === 'function') return window.readJsonResponse(response);
        return response.json();
    }
    function api(url, options) {
        return ensureAPI().then(function () {
            return fetch(apiPath(url), options);
        }).then(readJSON).then(function (json) {
            if (!json || json.code !== 200) {
                var err = new Error((json && (json.msg || json.__error)) || '接口返回异常');
                // 把限流码与 Retry-After 带出去：429 是可恢复的「太频繁」，
                // 不能被当成「数据库连不上」显示成离线空态。
                err.code = json && json.code;
                err.retryAfter = Number(json && json.retryAfter) || 0;
                throw err;
            }
            return json.data;
        });
    }
    function fallbackImage() {
        var svg = '<svg xmlns="http://www.w3.org/2000/svg" width="640" height="480"><defs><linearGradient id="g" x1="0" x2="1" y1="0" y2="1"><stop stop-color="#d9dee6"/><stop offset="1" stop-color="#b8c4d2"/></linearGradient></defs><rect width="640" height="480" fill="url(#g)"/><circle cx="320" cy="225" r="74" fill="none" stroke="rgba(255,255,255,.65)" stroke-width="10"/><path d="M270 225h100M320 175v100" stroke="rgba(255,255,255,.65)" stroke-width="10"/><text x="320" y="355" text-anchor="middle" font-family="sans-serif" font-size="24" fill="rgba(23,36,62,.62)">纹样图待补</text></svg>';
        return 'data:image/svg+xml;charset=utf-8,' + encodeURIComponent(svg);
    }
    function ethnicDir(value) {
        if (typeof window.ethnicDir === 'function') return window.ethnicDir(value);
        return ETHNIC_DIR[value] || encodeURIComponent(value || '');
    }
    function canonicalFallback(item) {
        if (!item || !item.id) return fallbackImage();
        return pageAsset('pattern-img/' + ethnicDir(item.ethnicity) + '/' + item.id + '.jpg');
    }
    function imageURL(item) {
        var value = item && (item.image || item.path);
        if (!value) return canonicalFallback(item);
        if (/^https?:\/\//i.test(value)) return safeURL(value);
        // 排除 //evil.com 这类协议相对 URL，只有站内绝对路径才交给 apiPath。
        if (/^\/[^\/]/.test(value)) return apiPath(value);
        if (/^database\//.test(value)) return pageAsset(value);
        if (/^\.\//.test(value)) return pageAsset(value.slice(2));
        // javascript: / data:text/html 等未知协议一律不当 URL 用，
        // 回退到站内占位图，堵住数据驱动的 XSS 面。
        return canonicalFallback(item);
    }
    function codeOf(item) {
        return (item && (item.code || item.data_collection_code || item.dataCollectionCode)) ||
            ('SQN-' + String((item && item.id) || '').padStart(4, '0'));
    }
    function rightsOf(item) { return (item && item.copyright) || '待确权'; }
    function priceOf(item) {
        var price = Number(item && item.price);
        if (item && item.copyright === '已确权' && price > 0) return '¥' + price.toLocaleString('zh-CN');
        return '商务询价';
    }
    function localRecords() {
        var data = window.patternData;
        if (!Array.isArray(data) && typeof patternData !== 'undefined') data = patternData;
        return Array.isArray(data) ? data : [];
    }
    function notify(text) {
        if (typeof window.showToast === 'function') window.showToast(text);
        else console.log('[纹样库] ' + text);
    }

    // ============================================================
    // 选样篮：商业选样的真实工作流
    // ------------------------------------------------------------
    // 采购方看纹样从来不是「看一张」，而是「挑几张摆一起比」。
    // 因此要做的是可累积、可持久、可并排对比的选样篮，而不是单个收藏按钮：
    //   · localStorage 持久化 —— 客户来回翻页/刷新不丢已选；
    //   · 上限 8 件，并排对比固定 4 列 —— 再多屏幕上也看不清细节；
    //   · 只存展示所需的最小字段快照，不缓存整条档案，避免与库内数据长期漂移；
    //     打开对比时以快照为准，编号可回查最新档案。
    // ============================================================
    var BASKET_KEY = 'srxz_pattern_basket_v1';
    var BASKET_MAX = 8;
    var COMPARE_MAX = 4;

    function loadBasket() {
        try {
            var raw = window.localStorage.getItem(BASKET_KEY);
            var arr = raw ? JSON.parse(raw) : [];
            if (!Array.isArray(arr)) return [];
            return arr.filter(function (x) {
                return x && isFinite(Number(x.id)) && Number(x.id) > 0;
            }).slice(0, BASKET_MAX);
        } catch (e) {
            // 隐私模式 / 禁用存储时 localStorage 会抛错，不能让它拖垮整页
            return [];
        }
    }

    function saveBasket() {
        try { window.localStorage.setItem(BASKET_KEY, JSON.stringify(basket)); }
        catch (e) { /* 存不下就只在当前会话内有效 */ }
    }

    var basket = loadBasket();

    function basketItem(p) {
        return {
            id: Number(p.id),
            name: p.name || '',
            image: p.image || '',
            ethnicity: p.ethnicity || '',
            category: p.category || '',
            craft: p.craft || '',
            copyright: p.copyright || '',
            price: p.price,
            code: codeOf(p)
        };
    }

    function inBasket(id) {
        var target = Number(id);
        for (var i = 0; i < basket.length; i++) {
            if (Number(basket[i].id) === target) return true;
        }
        return false;
    }

    function findKnownPattern(id) {
        var target = Number(id);
        for (var i = 0; i < state.items.length; i++) {
            if (Number(state.items[i].id) === target) return state.items[i];
        }
        var current = window.__currentModalPattern;
        if (current && Number(current.id) === target) return current;
        var local = localRecords();
        for (var j = 0; j < local.length; j++) {
            if (Number(local[j].id) === target) return local[j];
        }
        return null;
    }

    function toggleBasket(id) {
        var target = Number(id);
        for (var i = 0; i < basket.length; i++) {
            if (Number(basket[i].id) === target) {
                basket.splice(i, 1);
                saveBasket();
                renderBasket();
                notify('已移出选样');
                return;
            }
        }
        if (basket.length >= BASKET_MAX) {
            notify('选样篮最多 ' + BASKET_MAX + ' 件，请先移出一件');
            return;
        }
        var p = findKnownPattern(target);
        if (!p) { notify('未能读取该纹样，请刷新后重试'); return; }
        basket.push(basketItem(p));
        saveBasket();
        renderBasket();
        notify('已加入选样（' + basket.length + ' 件）');
    }

    function clearBasket() {
        if (!basket.length) return;
        basket = [];
        saveBasket();
        renderBasket();
        notify('选样篮已清空');
    }

    function renderBasket() {
        var bar = $('plBasketBar');
        if (bar) bar.classList.toggle('show', basket.length > 0);
        var count = $('plBasketCount');
        if (count) count.textContent = String(basket.length);
        // 卡片上的按钮要跟着变状态：已选的显示实心勾，否则用户不知道点过没有。
        Array.prototype.forEach.call(document.querySelectorAll('[data-pick]'), function (btn) {
            var picked = inBasket(btn.dataset.pick);
            btn.classList.toggle('picked', picked);
            btn.setAttribute('aria-pressed', picked ? 'true' : 'false');
            btn.title = picked ? '移出选样' : '加入选样';
            btn.innerHTML = '<i class="fas fa-' + (picked ? 'check' : 'plus') + '"></i>';
        });
        // 详情弹窗里的那颗按钮文案也要同步，否则点了没反馈。
        var detailPick = $('plDetailPick');
        if (detailPick && detailPick.dataset.detailPick) {
            var on = inBasket(detailPick.dataset.detailPick);
            detailPick.innerHTML = '<i class="fas fa-layer-group mr-2"></i>' + (on ? '移出选样' : '加入选样');
        }
    }

    function compareBodyHTML() {
        var items = basket.slice(0, COMPARE_MAX);
        if (!items.length) return '<div class="pl-empty"><i class="fas fa-layer-group"></i><strong>选样篮是空的</strong><p>在纹样卡片右上角点「+」即可加入选样。</p></div>';
        var head = '<div class="pl-compare-cell is-label"></div>';
        items.forEach(function (p) {
            head += '<div class="pl-compare-cell pl-compare-head">' +
                '<img src="' + esc(imageURL(p)) + '" alt="' + esc(p.name) + '" data-fallback="' + esc(fallbackImage()) + '" onerror="if(this.dataset.fallback){this.onerror=null;this.src=this.dataset.fallback;}">' +
                '<button type="button" class="pl-compare-del" data-unpick="' + Number(p.id) + '" aria-label="移出 ' + esc(p.name) + '"><i class="fas fa-xmark"></i></button>' +
                '</div>';
        });
        function row(label, pick) {
            var html = '<div class="pl-compare-cell is-label">' + esc(label) + '</div>';
            items.forEach(function (p) {
                html += '<div class="pl-compare-cell">' + pick(p) + '</div>';
            });
            return html;
        }
        var body = head +
            row('名称', function (p) { return '<strong>' + esc(p.name) + '</strong>'; }) +
            row('民族', function (p) { return esc(p.ethnicity || '待核'); }) +
            row('分类', function (p) { return esc(p.category || '待补'); }) +
            row('工艺', function (p) { return esc(p.craft || '待补'); }) +
            row('授权状态', function (p) {
                var ok = rightsOf(p) === '已确权';
                return '<span class="pl-pill ' + (ok ? 'ok' : 'warn') + '">' + esc(rightsOf(p)) + '</span>';
            }) +
            row('报价', function (p) { return esc(priceOf(p)); }) +
            row('编号', function (p) { return esc(p.code || ''); }) +
            row('档案', function (p) {
                return '<button type="button" class="pl-btn tiny" data-open="' + Number(p.id) + '">查看详情</button>';
            });
        var note = '';
        if (basket.length > COMPARE_MAX) {
            note = '<p class="pl-compare-note">已选 ' + basket.length + ' 件，对比区只显示前 ' + COMPARE_MAX + ' 件。</p>';
        }
        return '<div class="pl-compare-grid" style="grid-template-columns:120px repeat(' + items.length + ', minmax(0,1fr))">' + body + '</div>' + note;
    }

    function openCompare() {
        var modal = $('plCompare');
        if (!modal) return;
        var body = $('plCompareBody');
        if (body) body.innerHTML = compareBodyHTML();
        modal.classList.add('open');
        modal.setAttribute('aria-hidden', 'false');
        document.body.style.overflow = 'hidden';
        var close = modal.querySelector('.pl-compare-close');
        if (close) { try { close.focus(); } catch (e) {} }
    }

    // 遮罩层负责关闭、对话框内部 stopPropagation —— 因此这里不需要再看
    // event.target，传不传事件都一样，避免「点对话框里的空白就关掉」。
    function closeCompare() {
        var modal = $('plCompare');
        if (!modal) return;
        modal.classList.remove('open');
        modal.setAttribute('aria-hidden', 'true');
        if (!$('patternModal') || !$('patternModal').classList.contains('open')) {
            document.body.style.overflow = '';
        }
    }

    var TEMPLATE = `
    <div class="pl-container pl-main">
        <div class="pl-overview">
            <div><strong id="plStatTotal">—</strong><span>可浏览纹样</span></div>
            <div><strong id="plStatEthnic">—</strong><span>民族维度</span></div>
            <div><strong id="plStatCategory">—</strong><span>纹样分类</span></div>
        </div>
        <div class="pl-tabs">
            <div class="pl-tab-group" role="tablist">
                <button type="button" id="tabTraditional" class="pl-tab active" onclick="switchPatternTab('traditional')"><i class="fas fa-scroll mr-2"></i>馆藏纹样 <span id="plTraditionalCount"></span></button>
                <button type="button" id="tabInnovative" class="pl-tab" onclick="switchPatternTab('innovative')"><i class="fas fa-lightbulb mr-2"></i>创新案例</button>
            </div>
            <div class="pl-trust"><i class="fas fa-shield-halved"></i><span>权利状态可追溯 · 商业使用需先核权</span></div>
        </div>

        <div id="plCatalog">
            <div class="pl-panel pl-search-panel">
                <div class="pl-search-row">
                    <div class="pl-search-box">
                        <i class="fas fa-search"></i>
                        <input type="search" id="patternSearch" class="pl-input" autocomplete="off" aria-label="搜索纹样档案" placeholder="搜索名称、拼音（taiyangwen / tyw）、民族、编号；空格分隔多个条件…">
                        <button type="button" id="plClearSearch" class="pl-clear-search" title="清空" aria-label="清空搜索词"><i class="fas fa-xmark"></i></button>
                    </div>
                    <select id="sortSelect" class="pl-select" aria-label="排序方式">
                        <option value="default">默认排序</option>
                        <option value="newest">最新建档</option>
                        <option value="oldest">最早建档</option>
                        <option value="name">按名称</option>
                    </select>
                    <button type="button" id="plSearchBtn" class="pl-primary-btn"><i class="fas fa-search mr-2"></i>检索档案</button>
                </div>
                <p class="pl-search-hint"><i class="fas fa-circle-info"></i>支持拼音全拼与首字母（如 taiyangwen / tyw）；空格分隔表示「同时满足」，例如「白族 花」。</p>
                <div class="pl-filter-grid">
                    <div class="pl-field"><label for="plEthnic">民族</label><select id="plEthnic" class="pl-select" aria-label="按民族筛选"><option value="">全部民族</option></select></div>
                    <div class="pl-field"><label for="plCategory">分类</label><select id="plCategory" class="pl-select" aria-label="按分类筛选"><option value="">全部分类</option></select></div>
                    <div class="pl-field"><label for="plCraft">工艺</label><select id="plCraft" class="pl-select" aria-label="按工艺筛选"><option value="">全部工艺</option></select></div>
                    <div class="pl-field"><label for="plRights">授权状态</label><select id="plRights" class="pl-select" aria-label="按授权状态筛选"><option value="">全部状态</option></select></div>
                    <div class="pl-field"><label for="plPageSize">每页显示</label><select id="plPageSize" class="pl-select" aria-label="每页显示数量"><option value="24">24 件</option><option value="48">48 件</option></select></div>
                </div>
                <div id="plActive" class="pl-active-row" role="group" aria-label="当前筛选条件"></div>
            </div>

            <div class="pl-results-head">
                <div><h2>馆藏纹样</h2><p id="resultCount" aria-live="polite">正在读取数据库…</p></div>
                <div class="pl-view-note"><i class="fas fa-circle-info"></i><span>图片仅供选样与核验；未提供权利证明前不开放自助下载</span></div>
            </div>
            <div id="patternGrid" class="pl-grid"></div>
            <div id="pagination" class="pl-pagination"></div>

            <div class="pl-legal">
                <strong>商业使用说明：</strong>本次接入的馆藏图像按原文件名、民族目录及来源清单建立基础索引；名称、分类与工艺如标注为推断值，仅用于检索。来源清单中可核验的网络素材，其原始页面与校验信息已入档。所有标记为“待确权”的纹样，展示仅供研究与设计选型，商业使用前须完成权利人核验与书面授权。
            </div>
        </div>

        <div id="innovativeGrid" class="hidden grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-3 xl:grid-cols-4 gap-6 mb-8"></div>
        <div id="innovativePagination" class="hidden flex justify-center items-center gap-2 mt-8"></div>

        <!-- 选样篮工具条：有选中才浮出，避免空条常驻遮挡页脚 -->
        <div id="plBasketBar" class="pl-basket" role="region" aria-label="选样篮">
            <div class="pl-basket-info">
                <i class="fas fa-layer-group"></i>
                <span>已选 <strong id="plBasketCount">0</strong> 件</span>
            </div>
            <div class="pl-basket-actions">
                <button type="button" class="pl-btn tiny" onclick="clearBasket()">清空</button>
                <button type="button" class="pl-btn primary" onclick="openCompare()"><i class="fas fa-columns mr-2"></i>并排对比</button>
            </div>
        </div>
    </div>`;

    var MODAL_TEMPLATE = `
    <div class="pl-modal-dialog" role="dialog" aria-modal="true" aria-label="纹样档案详情" aria-labelledby="plModalTitle" tabindex="-1" onclick="event.stopPropagation()">
        <button type="button" class="pl-modal-close" onclick="closePatternModal()" aria-label="关闭纹样档案"><i class="fas fa-xmark"></i></button>
        <div id="modalContent" class="pl-modal-scroll" aria-live="polite" aria-busy="false"></div>
    </div>`;

    // 对比弹窗挂在 body 上：它和 #patternModal 是两个独立层，
    // 放进 section 里会被 mount 的 innerHTML 重建顺手抹掉。
    var COMPARE_TEMPLATE = `
    <div class="pl-compare" id="plCompare" role="dialog" aria-modal="true" aria-label="纹样并排对比" aria-hidden="true" onclick="closeCompare()">
        <div class="pl-compare-dialog" onclick="event.stopPropagation()">
            <div class="pl-compare-top">
                <h2>并排对比</h2>
                <button type="button" class="pl-compare-close" onclick="closeCompare()" aria-label="关闭对比"><i class="fas fa-xmark"></i></button>
            </div>
            <div id="plCompareBody" class="pl-compare-body"></div>
        </div>
    </div>`;

    function setOptions(id, rows, label) {
        var select = $(id);
        if (!select) return;
        var current = select.value;
        var html = '<option value="">' + esc(label) + '</option>';
        (rows || []).forEach(function (row) {
            var value = typeof row === 'string' ? row : (row.v || row.value || '');
            var count = (row && row.n) ? '（' + Number(row.n) + '）' : '';
            if (value) html += '<option value="' + esc(value) + '">' + esc(value + count) + '</option>';
        });
        select.innerHTML = html;
        if (current) select.value = current;
    }

    // 分面联动：把当前条件带上，后端各维度按「除自己以外」的条件计数。
    // 这样选了「白族」之后，民族下拉里仍能看到「苗族（246）」，
    // 而不是各维度都只剩自己 —— 否则用户没法换条件。
    function facetParams() {
        var params = new URLSearchParams();
        if (state.q) params.set('q', state.q);
        if (state.ethnicity) params.set('ethnicity', state.ethnicity);
        if (state.category) params.set('category', state.category);
        if (state.craft) params.set('craft', state.craft);
        if (state.copyright) params.set('copyright', state.copyright);
        var qs = params.toString();
        return qs ? ('?' + qs) : '';
    }

    function loadFacets() {
        return api('/api/search/facets' + facetParams()).then(function (data) {
            state.facets = data;
            setOptions('plEthnic', data.ethnicity || [], '全部民族');
            setOptions('plCategory', data.category || [], '全部分类');
            setOptions('plCraft', data.craft || [], '全部工艺');
            setOptions('plRights', data.copyright || [], '全部状态');
        }).catch(function () {
            var data = localRecords().filter(function (p) { return p.display !== false; });
            var group = function (key) {
                var map = {};
                data.forEach(function (p) { map[p[key] || ''] = (map[p[key] || ''] || 0) + 1; });
                return Object.keys(map).filter(Boolean).map(function (v) { return { v: v, n: map[v] }; });
            };
            var facets = { ethnicity: group('ethnicity'), category: group('category'), craft: group('craft'), copyright: group('copyright') };
            state.facets = facets;
            setOptions('plEthnic', facets.ethnicity, '全部民族');
            setOptions('plCategory', facets.category, '全部分类');
            setOptions('plCraft', facets.craft, '全部工艺');
            setOptions('plRights', facets.copyright, '全部状态');
        });
    }

    function queryString() {
        var params = new URLSearchParams();
        params.set('limit', state.limit);
        params.set('offset', (state.page - 1) * state.limit);
        if (state.q) params.set('q', state.q);
        if (state.ethnicity) params.set('ethnicity', state.ethnicity);
        if (state.category) params.set('category', state.category);
        if (state.craft) params.set('craft', state.craft);
        if (state.copyright) params.set('copyright', state.copyright);
        if (state.sort && state.sort !== 'default') params.set('sort', state.sort);
        return params.toString();
    }

    // ---------- 筛选状态 ↔ URL ----------
    // 目标：刷新不丢条件、链接可直接分享给客户、浏览器前进/后退可用。
    // 只读写 pl_* 键，其他参数（page / 第三方埋点 / utm）原样保留。
    function readURLState() {
        var p = new URLSearchParams(location.search);
        function str(key, cap) { return (p.get(key) || '').trim().slice(0, cap); }
        function num(key) {
            var raw = p.get(key);
            if (raw == null || raw === '') return NaN;
            var v = Number(raw);
            return isFinite(v) ? v : NaN;
        }
        state.q = str(URL_KEYS.q, 80);              // 与后端 keyword[:80] 对齐
        state.ethnicity = str(URL_KEYS.ethnicity, 40);
        state.category = str(URL_KEYS.category, 40);
        state.craft = str(URL_KEYS.craft, 40);
        state.copyright = str(URL_KEYS.copyright, 40);
        var sort = str(URL_KEYS.sort, 20);
        state.sort = SORTS.indexOf(sort) >= 0 ? sort : 'default';
        var size = num(URL_KEYS.limit);
        state.limit = SIZES.indexOf(size) >= 0 ? size : LIMIT_DEFAULT;
        var page = num(URL_KEYS.page);
        state.page = (page >= 1) ? Math.min(100000, Math.floor(page)) : 1;
    }

    function writeURL(push) {
        if (!urlSync.enabled || urlSync.suppress ||
            typeof history === 'undefined' || !history.replaceState) return;
        try {
            var p = new URLSearchParams(location.search);
            Object.keys(URL_KEYS).forEach(function (k) { p.delete(URL_KEYS[k]); });
            if (state.q) p.set(URL_KEYS.q, state.q);
            if (state.ethnicity) p.set(URL_KEYS.ethnicity, state.ethnicity);
            if (state.category) p.set(URL_KEYS.category, state.category);
            if (state.craft) p.set(URL_KEYS.craft, state.craft);
            if (state.copyright) p.set(URL_KEYS.copyright, state.copyright);
            if (state.sort !== 'default') p.set(URL_KEYS.sort, state.sort);
            if (state.limit !== LIMIT_DEFAULT) p.set(URL_KEYS.limit, String(state.limit));
            if (state.page > 1) p.set(URL_KEYS.page, String(state.page));
            var qs = p.toString();
            var url = location.pathname + (qs ? '?' + qs : '') + location.hash;
            if (push && history.pushState) history.pushState({ pl: true }, '', url);
            else history.replaceState({ pl: true }, '', url);
        } catch (e) {
            // file:// / 隐私模式下 history 可能抛异常，检索功能不受影响。
        }
    }

    function localBrowse() {
        var q = state.q.toLowerCase();
        var rows = localRecords().filter(function (p) {
            if (p.display === false) return false;
            if (state.ethnicity && p.ethnicity !== state.ethnicity) return false;
            if (state.category && p.category !== state.category) return false;
            if (state.craft && p.craft !== state.craft) return false;
            if (state.copyright && p.copyright !== state.copyright) return false;
            if (!q) return true;
            return [p.name, p.ethnicity, p.category, p.craft, p.features, p.description,
                    p.meaning, p.region, p.village, p.data_collection_code]
                .join(' ').toLowerCase().indexOf(q) !== -1;
        });
        if (state.sort === 'name') rows.sort(function (a, b) { return String(a.name).localeCompare(String(b.name), 'zh'); });
        else if (state.sort === 'newest') rows.sort(function (a, b) { return b.id - a.id; });
        else rows.sort(function (a, b) { return a.id - b.id; });
        var start = (state.page - 1) * state.limit;
        return { total: rows.length, items: rows.slice(start, start + state.limit) };
    }

    function renderActive() {
        var box = $('plActive');
        if (!box) return;
        var chips = [];
        var pairs = [
            ['关键词', 'q'], ['民族', 'ethnicity'], ['分类', 'category'],
            ['工艺', 'craft'], ['授权状态', 'copyright']
        ];
        pairs.forEach(function (pair) {
            if (state[pair[1]]) chips.push(
                '<button type="button" class="pl-chip" data-filter="' + pair[1] + '">' + esc(pair[0] + '：' + state[pair[1]]) + '<i class="fas fa-xmark"></i></button>');
        });
        box.innerHTML = '<span class="pl-active-label">当前条件</span>' +
            (chips.length ? chips.join('') : '<span class="pl-active-label">全部馆藏纹样</span>') +
            '<button type="button" class="pl-reset" onclick="resetFilters()"><i class="fas fa-rotate-left mr-1"></i>重置条件</button>';
        // 事件在 bind() 里对容器委托一次；这里只换 innerHTML，不再逐按钮绑定。
    }

    function cardHTML(item) {
        var image = imageURL(item);
        // 占位图必须是 data URI：imageURL() 在 image 为空时已经把
        // pattern-img/<dir>/<id>.jpg 当作 src 试过一轮，若再用同一个
        // 地址当 fallback，onerror 只会把破图换成同一张破图。
        var fallback = fallbackImage();
        var rights = rightsOf(item);
        var ok = rights === '已确权';
        var code = codeOf(item);
        return '<article class="pl-card" data-id="' + Number(item.id) + '" tabindex="0" role="button" aria-label="查看 ' + esc(item.name) + ' 档案">' +
            '<div class="pl-card-media">' +
                '<img src="' + esc(image) + '" data-fallback="' + esc(fallback) + '" alt="' + esc(item.name) + '" loading="lazy" onerror="if(this.dataset.fallback){this.onerror=null;this.src=this.dataset.fallback;}">' +
                '<span class="pl-badge">' + esc(item.category || '图案纹') + '</span>' +
                '<span class="pl-rights ' + (ok ? 'ok' : '') + '">' + esc(rights) + '</span>' +
                // 选样按钮必须自己带 data-pick：卡片点击是打开详情，
                // 这里靠事件委托里 stopPropagation 拦下来，避免误开弹窗。
                '<button type="button" class="pl-pick" data-pick="' + Number(item.id) + '" aria-pressed="false" title="加入选样" aria-label="加入选样 ' + esc(item.name) + '"><i class="fas fa-plus"></i></button>' +
                '<span class="pl-card-open"><i class="fas fa-arrow-up-right-from-square"></i>查看档案</span>' +
            '</div>' +
            '<div class="pl-card-body">' +
                '<h3 class="pl-card-title" title="' + esc(item.name) + '">' + mark(item.name) +
                    (pinyinHit(item) ? '<span class="pl-pyhit" title="按拼音命中：' + esc(item.pinyin || '') + '">拼音</span>' : '') +
                '</h3>' +
                '<div class="pl-card-meta"><span>' + mark(item.ethnicity || '未标注') + '</span><span>' + mark(item.craft || '工艺待补') + '</span><span>' + mark(item.region || '产地待核') + '</span></div>' +
                '<div class="pl-card-foot"><span class="pl-code">' + mark(code) + '</span><span class="pl-price">' + esc(priceOf(item)) + '</span></div>' +
            '</div></article>';
    }

    function renderSkeleton() {
        var grid = $('patternGrid');
        if (!grid) return;
        var html = '';
        for (var i = 0; i < 8; i++) {
            html += '<div class="pl-skeleton"><div class="sk-media"></div><div class="sk-line"></div><div class="sk-line short"></div></div>';
        }
        grid.innerHTML = html;
    }

    function renderItems(items, total, offline) {
        var grid = $('patternGrid');
        if (!grid) return;
        if (!items || !items.length) {
            // 「没数据」和「服务挂了」必须区分开，否则用户会误判库里没有纹样。
            grid.innerHTML = offline
                ? '<div class="pl-empty"><i class="fas fa-plug-circle-xmark"></i><strong>纹样数据库暂时无法连接</strong>' +
                  '<p>未能读取在线档案，请检查服务后重试。</p>' +
                  '<button type="button" class="pl-btn primary" id="plRetry">重新连接</button></div>'
                : '<div class="pl-empty"><i class="fas fa-magnifying-glass"></i><strong>没有找到匹配的纹样</strong><p>试试减少筛选条件，或更换名称、民族、工艺关键词。</p></div>';
            // 「重新连接」也由 #patternGrid 的委托处理，见 bind()。
        } else {
            grid.innerHTML = items.map(cardHTML).join('');
            // 新渲染的卡片默认是「未选」状态，必须按篮子里的实际内容回填，
            // 否则翻页回来会看到已选的纹样又变成「+」。
            renderBasket();
        }
        var count = $('resultCount');
        if (count) count.textContent = '共 ' + Number(total || 0).toLocaleString('zh-CN') + ' 件档案' +
            (offline ? ' · 后端未连接，当前展示页面快照' : ' · 数据实时来自纹样数据库');
        var statTotal = $('plStatTotal');
        if (statTotal && !offline) statTotal.textContent = Number(total || 0).toLocaleString('zh-CN');
        updateStats();
        renderPagination();
        // 卡片 click / keydown 由 #patternGrid 容器委托一次。
        // 每页 24~48 张卡 × 2 个监听 = 最多 96 次绑定，翻页时先销毁再重建；
        // 委托后重渲染只是换 innerHTML，监听器始终只有一个。
    }

    function updateStats() {
        var facets = state.facets || {};
        var total = state.total || localRecords().filter(function (p) { return p.display !== false; }).length;
        var el = $('plStatTotal'); if (el) el.textContent = Number(total).toLocaleString('zh-CN');
        el = $('plStatEthnic'); if (el) el.textContent = (facets.ethnicity || []).length || '—';
        el = $('plStatCategory'); if (el) el.textContent = (facets.category || []).length || '—';
        el = $('plTraditionalCount'); if (el) el.textContent = '';
    }

    function renderPagination() {
        var box = $('pagination');
        if (!box) return;
        var pages = Math.max(1, Math.ceil((state.total || 0) / state.limit));
        if (state.page > pages) state.page = pages;
        box.setAttribute('role', 'navigation');
        box.setAttribute('aria-label', '纹样列表分页');
        var html = '<button type="button" class="pl-page-btn" aria-label="上一页" data-page="' + (state.page - 1) + '"' + (state.page <= 1 ? ' disabled' : '') + '><i class="fas fa-chevron-left"></i></button>';
        var candidates = [1, pages];
        for (var i = state.page - 2; i <= state.page + 2; i++) if (i >= 1 && i <= pages) candidates.push(i);
        candidates = candidates.filter(function (v, i, arr) { return arr.indexOf(v) === i; }).sort(function (a, b) { return a - b; });
        var last = 0;
        candidates.forEach(function (page) {
            if (last && page - last > 1) html += '<span class="pl-page-info">…</span>';
            html += '<button type="button" class="pl-page-btn ' + (page === state.page ? 'active' : '') + '"' +
                ' aria-label="第 ' + page + ' 页"' + (page === state.page ? ' aria-current="page"' : '') +
                ' data-page="' + page + '">' + page + '</button>';
            last = page;
        });
        html += '<button type="button" class="pl-page-btn" aria-label="下一页" data-page="' + (state.page + 1) + '"' + (state.page >= pages ? ' disabled' : '') + '><i class="fas fa-chevron-right"></i></button>';
        html += '<span class="pl-page-info">' + state.page + ' / ' + pages + ' 页</span>';
        box.innerHTML = html;
        // 分页按钮由 #pagination 容器委托一次，见 bind()。
    }

    function maxPage() {
        return Math.max(1, Math.ceil((state.total || 0) / state.limit));
    }

    function scrollResults() {
        // 翻页时用户视线停在页脚的分页控件上，新卡片在上方，
        // 不滚动会让人以为「点了没反应」。只在标签页可见时滚。
        var head = document.querySelector('.pl-results-head');
        if (!head || head.offsetParent === null) return;
        var y = head.getBoundingClientRect().top + window.pageYOffset - 12;
        try { window.scrollTo({ top: Math.max(0, y), behavior: 'smooth' }); }
        catch (e) { window.scrollTo(0, Math.max(0, y)); }
    }

    var lastKey = '';
    // push=true 的调用方是「离散操作」（改筛选 / 翻页 / 点检索），
    // 会留下一条历史记录供前进后退；输入防抖只走 replaceState，不污染历史。
    // scroll=true 仅用于翻页，把视线带回结果区顶部。
    // retried=true 表示这是 429 退避后的第二次尝试，避免无限重试。
    function load(force, push, scroll, retried) {
        if (!state.ready) return Promise.resolve();
        // 输入后立刻点「检索档案」/改筛选时，取消尚未触发的防抖请求，
        // 避免同条件连发两次、骨架屏闪两遍。429 退避定时器同理要作废。
        if (searchTimer) { clearTimeout(searchTimer); searchTimer = null; }
        if (retryTimer) { clearTimeout(retryTimer); retryTimer = null; }
        var key = JSON.stringify([state.q, state.ethnicity, state.category, state.craft,
                                  state.copyright, state.sort, state.page, state.limit]);
        if (!force && key === lastKey && state.loaded) return Promise.resolve();
        lastKey = key;
        writeURL(!!push);
        var seq = ++requestSeq;
        if (listAbort) listAbort.abort();
        var controller = new AbortController();
        listAbort = controller;
        state.loading = true;
        state.offline = false;
        renderSkeleton();
        renderActive();
        if (scroll) scrollResults();
        var url = '/api/search/patterns?' + queryString();
        return api(url, { signal: controller.signal }).then(function (data) {
            if (seq !== requestSeq) return;
            state.total = Number(data.total || 0);
            state.items = data.items || [];
            state.loaded = true;
            renderItems(state.items, state.total, false);
            state.loading = false;
            // 筛选条件变了才重算分面，避免每次输入都多打一个请求；
            // 只在离散操作里置脏，失败时保持原分面不闪烁。
            if (state.facetsDirty) {
                state.facetsDirty = false;
                loadFacets();
            }
        }).catch(function (error) {
            if (error && error.name === 'AbortError') return;
            if (seq !== requestSeq) return;
            // 429 只说明「太频繁」，不是故障：按服务端 retryAfter 退避重试一次。
            // 期间保留骨架屏、不进 offline 分支；用户若已改了条件，seq 变化
            // 会让这次重试自动作废，不会用旧结果覆盖新查询。
            if (error && error.code === 429 && !retried) {
                var wait = Math.min(3000, Math.max(300, (error.retryAfter || 1) * 1000));
                retryTimer = setTimeout(function () {
                    retryTimer = null;
                    if (seq !== requestSeq) return;
                    load(true, false, false, true);
                }, wait);
                return;
            }
            state.offline = true;
            var local = localBrowse();
            state.total = local.total;
            state.items = local.items;
            state.loaded = true;
            // 失败不写入成功缓存：下次进入纹样库要能自动重新连后端，
            // 而不是命中 lastKey 一直停在页面快照上。
            lastKey = '';
            renderItems(local.items, local.total, true);
            state.loading = false;
            console.warn('[纹样库] 后端查询失败，已使用页面快照：', error);
        });
    }

    function syncControls() {
        var input = $('patternSearch'); if (input && input.value !== state.q) input.value = state.q;
        var map = { sortSelect: 'sort', plEthnic: 'ethnicity', plCategory: 'category', plCraft: 'craft', plRights: 'copyright', plPageSize: 'limit' };
        Object.keys(map).forEach(function (id) {
            var el = $(id);
            if (!el) return;
            var value = state[map[id]];
            el.value = (id === 'plPageSize') ? String(value) : value;
        });
    }

    function resetFilters() {
        state.q = ''; state.ethnicity = ''; state.category = ''; state.craft = '';
        state.copyright = ''; state.sort = 'default'; state.page = 1; state.limit = LIMIT_DEFAULT;
        state.facetsDirty = true;
        syncControls();
        load(true, true);
    }

    function onSearchInput(event) {
        state.q = ($('patternSearch') || {}).value || '';
        state.page = 1;
        if (searchTimer) clearTimeout(searchTimer);
        if (event && event.key === 'Enter') { load(true, true); return; }
        searchTimer = setTimeout(function () { load(true); }, 320);
    }

    function detailFromLocal(id) {
        var rows = localRecords();
        for (var i = 0; i < rows.length; i++) if (String(rows[i].id) === String(id)) return rows[i];
        return null;
    }

    function sourceBlock(source) {
        if (!source || !source.original_name) return '';
        var link = safeURL(source.source_url);
        var imageLink = safeURL(source.source_image_url);
        return '<div class="pl-section"><h3>素材溯源</h3><p>原文件：' + esc(source.original_name) +
            (source.width ? ' · ' + Number(source.width) + '×' + Number(source.height) + 'px' : '') +
            '</p><p>检索关键词：' + esc(source.source_keyword || '未标注') + '</p>' +
            (link ? '<p>来源页面：<a class="pl-source-link" href="' + esc(link) + '" target="_blank" rel="noopener noreferrer">打开原始页面 <i class="fas fa-arrow-up-right-from-square"></i></a></p>' : '<p>来源页面：待补录</p>') +
            (imageLink ? '<p>素材地址：<a class="pl-source-link" href="' + esc(imageLink) + '" target="_blank" rel="noopener noreferrer">打开图片地址</a></p>' : '') +
            '</div>';
    }

    // ===== 档案字段"占位话术"识别（迁移自老版 index.html showPatternDetail）=====
    // 库里大量记录的 description / meaning / cultural_origin 是模板占位，
    // 不能当"已核实阐述"直接展示。命中这些形态就走"待补录"分支。
    function isPending(text) {
        var s = String(text == null ? '' : text);
        if (!s.trim()) return true;
        return /（?待补[：:）)]|待补录|待采集|待核验|待录入|待传承人口述|待设计稿完成后/.test(s);
    }

    // 完整度六维徽标 + 进度条：图/村寨/描述/寓意/三段/确权。
    // 老版在 index.html 做得很清楚，这里原样迁移语义，样式换成 pl-* 类。
    function completenessBadge(p) {
        var comp = Number(p.completeness || 0);
        var pct = Math.min(100, Math.round(comp / 85 * 100));
        var bar = comp >= 70 ? 'var(--pl-green)' : (comp >= 60 ? 'var(--pl-amber)' : 'var(--pl-red)');
        function dim(ok, label) {
            return '<span class="pl-dim ' + (ok ? 'ok' : '') + '">' + esc(label) + (ok ? '✓' : '待补') + '</span>';
        }
        var imageOk = p.imageStatus === 'real' || p.imageStatus === 'web' || !!p.image;
        var villageOk = !!p.village && !isPending(p.village);
        var descOk = !isPending(p.description);
        var meanOk = !isPending(p.meaning);
        var triadOk = p.copywrite_status === 'completed';
        var rightOk = p.copyright === '已确权';
        return '<div class="pl-completeness">' +
            '<div class="pl-completeness-top">' +
                '<span>采集档案完整度</span><strong>' + comp + '/85 分</strong>' +
            '</div>' +
            '<div class="pl-dims">' +
                dim(imageOk, '图像') + dim(villageOk, '村寨') + dim(descOk, '描述') +
                dim(meanOk, '寓意') + dim(triadOk, '三段') + dim(rightOk, '确权') +
            '</div>' +
            '<div class="pl-progress"><i style="width:' + pct + '%;background:' + bar + '"></i></div>' +
        '</div>';
    }

    // 三段式纹样基因档案：completed 才展示壹贰叁全文；否则显示"采集中"提示，
    // 不把模板占位话术当真实阐述列出来（老版 index.html 的行为）。
    function triadSection(p) {
        if (p.copywrite_status === 'completed') {
            return '<div class="pl-triad">' +
                '<div class="pl-triad-head"><i class="fas fa-feather-alt"></i><div>' +
                    '<h3>三段式纹样基因档案</h3><p>文化溯源 · 现代演绎 · 消费联想</p>' +
                '</div></div>' +
                '<div class="pl-triad-item"><span class="pl-triad-no one">壹</span><div>' +
                    '<h4>文化溯源</h4><p>' + esc(isPending(p.cultural_origin) ? '文化溯源待录入' : p.cultural_origin) + '</p></div></div>' +
                '<div class="pl-triad-item"><span class="pl-triad-no two">贰</span><div>' +
                    '<h4>现代演绎</h4><p>' + esc(isPending(p.modern_application) ? '现代演绎待录入' : p.modern_application) + '</p></div></div>' +
                '<div class="pl-triad-item"><span class="pl-triad-no three">叁</span><div>' +
                    '<h4>消费联想</h4><p>' + esc(isPending(p.consumer_vision) ? '消费联想待录入' : p.consumer_vision) + '</p></div></div>' +
            '</div>';
        }
        // 采集中：只显示首句真实采集说明，不列整段模板话术
        var lead = String(p.cultural_origin || '').split('。')[0];
        if (isPending(lead) || !lead) {
            lead = '本纹样属于田野采集纹样，由贵州人文科技学院素染新章团队 2024 年田野采集中获得。';
        }
        return '<div class="pl-triad pending">' +
            '<div class="pl-triad-pending-head"><i class="fas fa-hourglass-half"></i>' +
                '<h3>三段式纹样基因档案（采集中）</h3></div>' +
            '<p>' + esc(lead) + '。</p>' +
            '<div class="pl-triad-plan"><span><i class="fas fa-calendar-check"></i>计划完成：2026.7–2026.8</span>' +
                '<span><i class="fas fa-users"></i>团队赴产地采访传承人</span></div>' +
        '</div>';
    }

    // 字段正文：实质内容照常显示；占位话术显示明确的"待补录"提示，不冒充阐述
    function fieldOrPending(label, value, note) {
        if (isPending(value)) {
            return '<div class="pl-section pl-pending"><h3>' + esc(label) + '</h3>' +
                '<p><i class="fas fa-circle-info"></i>资料待补录 · ' + esc(note || '需田野采集与传承人核验') + '</p></div>';
        }
        return '<div class="pl-section"><h3>' + esc(label) + '</h3><p>' + esc(value) + '</p></div>';
    }

    function modalHTML(p, extra) {
        var tags = extra.tags || [];
        var assets = extra.assets || [];
        var source = extra.source || {};
        var fullAsset = '';
        assets.forEach(function (asset) { if (asset.kind === 'photo' && !fullAsset) fullAsset = asset.path; });
        // 详情接口不可用时 data.assets 为空，用缩略图路径推一份高清地址，
        // 保证「查看高清」入口在降级状态下仍然存在。
        if (!fullAsset && p.image && /\/thumbs\//.test(p.image)) {
            fullAsset = p.image.replace('/thumbs/', '/assets/');
        }
        var full = fullAsset ? imageURL({ image: fullAsset }) : imageURL(p);
        var fallback = fallbackImage();
        var rights = rightsOf(p);
        var ok = rights === '已确权';
        var code = codeOf(p);
        var inferred = !!source.original_name;
        return '<div class="pl-modal-media">' +
                '<img id="modalImage" src="' + esc(full) + '" alt="' + esc(p.name) + '" data-fallback="' + esc(fallback) + '" onerror="if(this.dataset.fallback){this.onerror=null;this.src=this.dataset.fallback;}">' +
            '</div>' +
            '<div class="pl-modal-content">' +
                '<div class="pl-modal-kicker">PATTERN DOSSIER · ' + esc(code) + '</div>' +
                '<h2 id="plModalTitle">' + esc(p.name) + '</h2>' +
                '<div class="pl-modal-sub">' + esc(p.ethnicity || '民族待核') + ' · ' + esc(p.category || '图案纹') + ' · ' + esc(p.craft || '工艺待补') + '</div>' +
                '<div class="pl-status-row">' +
                    '<span class="pl-pill ' + (ok ? 'ok' : 'warn') + '">' + esc(rights) + '</span>' +
                    '<span class="pl-pill">' + esc(priceOf(p)) + '</span>' +
                    '<span class="pl-pill">' + (p.imageStatus === 'real' ? '田野实拍' : '馆藏图像') + '</span>' +
                    (p.endangered ? '<span class="pl-pill warn">濒危纹样</span>' : '') +
                '</div>' +
                completenessBadge(p) +
                '<div class="pl-info-grid">' +
                    '<div class="pl-info"><span>采集编号</span><strong>' + esc(p.data_collection_code || code) + '</strong></div>' +
                    '<div class="pl-info"><span>资料状态</span><strong>' + (p.copywrite_status === 'completed' ? '三段式档案已完成' : '基础建档 / 待核验') + '</strong></div>' +
                    '<div class="pl-info"><span>民族 / 类别</span><strong>' + esc(p.ethnicity || '待核') + ' · ' + esc(p.category || '图案纹') + '</strong></div>' +
                    '<div class="pl-info"><span>采集日期</span><strong>' + esc(p.collectDate || '待补录') + '</strong></div>' +
                '</div>' +
                fieldOrPending('产地', isPending(p.village) ? p.region : p.village, '具体村寨需田野采集') +
                fieldOrPending('构图与资料', p.description, '需构图特征与纹样元素采集') +
                fieldOrPending('文化寓意', p.meaning, '需传承人口述核验，暂不臆测') +
                triadSection(p) +
                (tags.length ? '<div class="pl-section"><h3>检索标签</h3><div class="pl-tags">' + tags.map(function (t) { return '<span class="pl-tag">' + esc(t) + '</span>'; }).join('') + '</div></div>' : '') +
                sourceBlock(source) +
                '<div class="pl-notice"><strong>授权提示：</strong>' +
                    (ok ? '该纹样标记为已确权，仍需确认具体授权范围、期限与使用场景。' : '该纹样尚未完成权利核验，当前仅用于研究、展示与商业选样；不得据此推定已获得商业授权。') +
                    (inferred ? ' 本条名称、分类与工艺可能由原始文件名推断，正式使用前需由专业人员复核。' : '') +
                '</div>' +
                '<div class="pl-modal-actions">' +
                    '<button type="button" id="plDetailPick" data-detail-pick="' + Number(p.id) + '" class="pl-btn" onclick="toggleBasket(' + Number(p.id) + ')"><i class="fas fa-layer-group mr-2"></i>' + (inBasket(p.id) ? '移出选样' : '加入选样') + '</button>' +
                    '<button type="button" class="pl-btn" onclick="copyPatternCode()"><i class="fas fa-copy mr-2"></i>复制编号</button>' +
                    (fullAsset ? '<a class="pl-btn" style="display:flex;align-items:center;justify-content:center;text-decoration:none" href="' + esc(imageURL({ image: fullAsset })) + '" target="_blank" rel="noopener noreferrer"><i class="fas fa-image mr-2"></i>查看高清</a>' : '') +
                    '<button type="button" class="pl-btn primary" onclick="consultPattern()"><i class="fas fa-handshake mr-2"></i>咨询授权</button>' +
                '</div>' +
            '</div>';
    }

    function showDetail(id) {
        var modal = $('patternModal');
        var content = $('modalContent');
        if (!modal || !content) return;
        var local = detailFromLocal(id);
        // 快速连点两张卡片时，先发后到的响应不能覆盖后点的档案，
        // 更不能把 __currentModalPattern 改成旧纹样 ——「复制编号」
        // 与「咨询授权」都读它，错了会把授权咨询挂到错误的档案上。
        var seq = ++detailSeq;
        if (detailAbort) { try { detailAbort.abort(); } catch (e) {} }
        detailAbort = (typeof AbortController === 'function') ? new AbortController() : null;
        window.__currentModalPattern = local || null;
        // 只在「首次打开」时记住触发元素；详情弹窗内再次点开别的档案时
        // 不要把它覆盖成弹窗里的按钮，否则关闭后焦点回不到卡片上。
        if (!modal.classList.contains('open')) lastFocused = document.activeElement;
        content.setAttribute('aria-busy', 'true');
        content.innerHTML = '<div class="pl-empty" style="grid-column:1/-1"><i class="fas fa-spinner fa-spin"></i>正在读取纹样档案…</div>';
        modal.classList.add('open');
        modal.setAttribute('aria-hidden', 'false');
        document.body.style.overflow = 'hidden';
        var dlg = modal.querySelector('.pl-modal-dialog');
        if (dlg) dlg.focus();
        api('/api/search/detail/' + encodeURIComponent(id),
            detailAbort ? { signal: detailAbort.signal } : undefined).then(function (data) {
            if (seq !== detailSeq) return;
            var p = data.pattern || data.brief || local;
            if (!p) throw new Error('未找到纹样');
            window.__currentModalPattern = p;
            content.innerHTML = modalHTML(p, data);
            content.setAttribute('aria-busy', 'false');
        }).catch(function (error) {
            if (seq !== detailSeq || (error && error.name === 'AbortError')) return;
            console.warn('[纹样库] 详情接口不可用，使用页面快照：', error);
            if (!local) {
                content.innerHTML = '<div class="pl-error" style="grid-column:1/-1"><i class="fas fa-triangle-exclamation"></i>档案读取失败，请稍后重试。</div>';
                content.setAttribute('aria-busy', 'false');
                return;
            }
            window.__currentModalPattern = local;
            content.innerHTML = modalHTML(local, { tags: [], assets: [], source: {} });
            content.setAttribute('aria-busy', 'false');
        });
    }

    function closeModal() {
        var modal = $('patternModal');
        // 关闭即作废在途详情请求，避免响应回来重新写 DOM / 全局变量。
        detailSeq += 1;
        if (detailAbort) { try { detailAbort.abort(); } catch (e) {} detailAbort = null; }
        window.__currentModalPattern = null;
        if (modal) {
            modal.classList.remove('open');
            modal.setAttribute('aria-hidden', 'true');
        }
        // 对比层可能还开着（从对比里点「查看详情」再返回），
        // 这时不能解锁滚动，否则背景会跟着滚。
        var cmp = $('plCompare');
        if (!cmp || !cmp.classList.contains('open')) {
            document.body.style.overflow = '';
        }
        // 焦点还给触发它的卡片/按钮，键盘用户不会丢失位置。
        if (lastFocused && document.contains(lastFocused)) {
            try { lastFocused.focus(); } catch (e) {}
        }
        // 触发元素可能被列表重渲染摘掉、或所在标签页隐藏而不可聚焦；
        // 此时焦点会滞留在已关闭的对话框里。兜底把它挪到可见的搜索框，
        // 至少保证不留在 aria-hidden=true 的容器中。
        var active = document.activeElement;
        if (active && modal && modal.contains(active)) {
            try { active.blur(); } catch (e) {}
            var search = $('patternSearch');
            if (search && search.offsetParent !== null) {
                try { search.focus(); } catch (e) {}
            }
        }
        lastFocused = null;
    }

    function copyPatternCode() {
        var record = window.__currentModalPattern || {};
        var text = String(codeOf(record));
        // 非安全上下文（http://局域网 IP、file://）没有 navigator.clipboard，
        // 用临时 textarea + execCommand 兜底，保证真的复制成功。
        function legacyCopy() {
            var ta = document.createElement('textarea');
            ta.value = text;
            ta.setAttribute('readonly', '');
            ta.style.position = 'fixed';
            ta.style.opacity = '0';
            document.body.appendChild(ta);
            ta.select();
            var done = false;
            try { done = document.execCommand('copy'); } catch (e) { done = false; }
            document.body.removeChild(ta);
            notify(done ? '档案编号已复制：' + text : '档案编号：' + text);
        }
        if (navigator.clipboard && navigator.clipboard.writeText) {
            navigator.clipboard.writeText(text).then(function () { notify('档案编号已复制：' + text); })
                .catch(legacyCopy);
        } else {
            legacyCopy();
        }
    }

    function consultPattern() {
        var record = window.__currentModalPattern || {};
        var code = codeOf(record);
        var name = record.name || '未命名纹样';
        closeModal();
        if (typeof window.navigateTo === 'function') window.navigateTo('contact', null);
        setTimeout(function () {
            var field = document.querySelector('#contactForm textarea[name="message"]');
            if (field) {
                field.value = '【纹样授权咨询】档案编号 ' + code + '，纹样名称：' + name + '。\n希望了解：授权范围、使用期限、地域、交付素材与报价。';
                field.focus();
                field.scrollIntoView({ behavior: 'smooth', block: 'center' });
            }
        }, 300);
    }

    function switchTab(tab) {
        var catalog = $('plCatalog');
        var innovGrid = $('innovativeGrid');
        var innovPag = $('innovativePagination');
        var trad = $('tabTraditional');
        var innov = $('tabInnovative');
        if (!catalog || !innovGrid) return;
        var isTrad = tab !== 'innovative';
        catalog.classList.toggle('hidden', !isTrad);
        innovGrid.classList.toggle('hidden', isTrad);
        if (innovPag) innovPag.classList.toggle('hidden', isTrad);
        if (trad) trad.classList.toggle('active', isTrad);
        if (innov) innov.classList.toggle('active', !isTrad);
        if (!isTrad && typeof window.renderInnovativePatterns === 'function') window.renderInnovativePatterns();
        if (isTrad) load();
    }

    function closestFrom(node, selector, root) {
        // 手写向上查找，避免依赖 Element.closest / 旧浏览器前缀。
        while (node && node !== root) {
            if (node.nodeType === 1 && node.matches && node.matches(selector)) return node;
            node = node.parentNode;
        }
        return null;
    }

    function focusables(root) {
        return Array.prototype.filter.call(
            root.querySelectorAll('a[href], button:not([disabled]), input:not([disabled]), ' +
                                 'select:not([disabled]), textarea:not([disabled]), ' +
                                 '[tabindex]:not([tabindex="-1"])'),
            function (el) { return el.offsetWidth > 0 || el.offsetHeight > 0 || el === document.activeElement; });
    }

    function bind() {
        var input = $('patternSearch');
        if (input) {
            input.addEventListener('input', onSearchInput);
            input.addEventListener('keyup', function (event) {
                if (event.key === 'Enter') { event.preventDefault(); onSearchInput(event); }
            });
        }
        var clear = $('plClearSearch');
        if (clear) clear.addEventListener('click', function () {
            state.q = ''; state.page = 1; syncControls(); load(true, true);
        });
        var searchBtn = $('plSearchBtn');
        if (searchBtn) searchBtn.addEventListener('click', function () {
            state.q = ($('patternSearch') || {}).value || '';
            state.page = 1; load(true, true);
        });
        var map = { sortSelect: 'sort', plEthnic: 'ethnicity', plCategory: 'category', plCraft: 'craft', plRights: 'copyright' };
        Object.keys(map).forEach(function (id) {
            var el = $(id);
            if (!el) return;
            el.addEventListener('change', function () {
                state[map[id]] = el.value;
                state.page = 1;
                // 排序不影响分面计数，只有筛选维度才需要重算。
                if (map[id] !== 'sort') state.facetsDirty = true;
                load(true, true);
            });
        });
        var pageSize = $('plPageSize');
        if (pageSize) pageSize.addEventListener('change', function () {
            state.limit = Math.max(1, Math.min(48, Number(pageSize.value) || 24));
            state.page = 1; load(true, true);
        });

        // ---------- 列表区事件委托 ----------
        // 卡片 / 分页 / 筛选条的内容每次 load 都会整块重建，逐元素绑定意味着
        // 每页最多 96 次 addEventListener 且全随 innerHTML 丢弃。改成容器级
        // 委托：整个页面生命周期只绑 4 个监听器，重渲染零绑定开销。
        var grid = $('patternGrid');
        if (grid) {
            grid.addEventListener('click', function (event) {
                if (closestFrom(event.target, '#plRetry', grid)) {
                    API_READY = null;       // 强制重新探测接口基址
                    load(true);
                    return;
                }
                // 选样按钮在卡片内部，必须先拦下来，否则会连带打开详情弹窗。
                var pick = closestFrom(event.target, '[data-pick]', grid);
                if (pick) {
                    event.preventDefault();
                    event.stopPropagation();
                    toggleBasket(pick.dataset.pick);
                    return;
                }
                var card = closestFrom(event.target, '.pl-card', grid);
                if (card) showDetail(card.dataset.id);
            });
            grid.addEventListener('keydown', function (event) {
                if (event.key !== 'Enter' && event.key !== ' ') return;
                var card = closestFrom(event.target, '.pl-card', grid);
                if (!card) return;
                event.preventDefault();
                showDetail(card.dataset.id);
            });
        }
        var pag = $('pagination');
        if (pag) pag.addEventListener('click', function (event) {
            var btn = closestFrom(event.target, 'button[data-page]', pag);
            if (!btn || btn.disabled) return;
            var page = Number(btn.dataset.page);
            if (page >= 1 && page <= maxPage()) {
                state.page = page;
                load(true, true, true);     // 翻页把视线带回结果区
            }
        });
        var active = $('plActive');
        if (active) active.addEventListener('click', function (event) {
            var chip = closestFrom(event.target, '[data-filter]', active);
            if (!chip) return;
            state[chip.dataset.filter] = '';
            state.page = 1;
            state.facetsDirty = true;
            syncControls();
            load(true, true);
        });

        // 对比弹窗：移出、查看详情，走**内容容器**委托。
        // ★ 不能挂在 #plCompare 根上：对话框有 onclick="event.stopPropagation()"
        //   用来阻止「点内容就关窗」，这同时也会挡住冒泡到根的委托，
        //   导致按钮点了完全没反应（实测 fired=0）。
        var compare = $('plCompareBody');
        if (compare) {
            compare.addEventListener('click', function (event) {
                var unpick = closestFrom(event.target, '[data-unpick]', compare);
                if (unpick) {
                    toggleBasket(unpick.dataset.unpick);
                    var body = $('plCompareBody');
                    if (body) body.innerHTML = compareBodyHTML();
                    if (!basket.length) closeCompare();
                    return;
                }
                var open = closestFrom(event.target, '[data-open]', compare);
                if (open) {
                    closeCompare();
                    showDetail(open.dataset.open);
                }
            });
        }

        // 弹窗可访问性：Esc 关闭 + Tab 焦点循环，避免焦点跑到背后的页面里。
        // ★ 这是 document 级监听，重复 mount 时必须只注册一次；handler 内部
        //   都是实时 $() 取值，所以注册一次即可长期有效。
        if (!bound) document.addEventListener('keydown', function (event) {
            var modal = $('patternModal');
            var open = modal && modal.classList.contains('open');
            if (event.key === 'Escape') {
                // 对比层可能叠在详情之上，先关最上面那层。
                var cmp = $('plCompare');
                if (cmp && cmp.classList.contains('open')) { closeCompare(); return; }
                if (open) { closeModal(); return; }
            }
            if (event.key !== 'Tab' || !open) return;
            var dlg = modal.querySelector('.pl-modal-dialog');
            if (!dlg) return;
            var nodes = focusables(dlg);
            if (!nodes.length) { event.preventDefault(); dlg.focus(); return; }
            var first = nodes[0], last = nodes[nodes.length - 1];
            if (event.shiftKey && (document.activeElement === first || document.activeElement === dlg)) {
                event.preventDefault(); last.focus();
            } else if (!event.shiftKey && document.activeElement === last) {
                event.preventDefault(); first.focus();
            }
        });
        bound = true;
        // 前进 / 后退：从地址栏恢复条件，且不要再写回 URL（会覆盖历史）。
        // 同样是 window 级监听，只在首次挂载时注册。
        if (!historyListenerAdded) window.addEventListener('popstate', function () {
            urlSync.suppress = true;
            try {
                readURLState();
                syncControls();
                renderActive();
                lastKey = '';
                state.facetsDirty = true;
                load(true);
            } finally {
                urlSync.suppress = false;
            }
        });
        historyListenerAdded = true;
    }

    function installOverrides() {
        window.renderPatterns = function () { return load(); };
        window.buildEthnicFilters = function () {};
        window.buildCategoryFilters = function () {};
        window.resetFilters = resetFilters;
        window.handleSort = function () { state.sort = ($('sortSelect') || {}).value || 'default'; state.page = 1; load(true, true); };
        window.handleSearch = function (event) {
            if (event && event.key && event.key !== 'Enter') return;
            if (event) event.preventDefault();
            state.q = ($('patternSearch') || {}).value || '';
            state.page = 1;
            load(true, true);
        };
        window.goBaiduSearch = function () { window.handleSearch(); };
        window.filterByEthnic = function (value) { state.ethnicity = value || ''; state.page = 1; state.facetsDirty = true; syncControls(); load(true, true); };
        window.filterByCategory = function (value) { state.category = value || ''; state.page = 1; state.facetsDirty = true; syncControls(); load(true, true); };
        window.goToPage = function (page) {
            state.page = Math.min(maxPage(), Math.max(1, Number(page) || 1));
            load(true, true, true);
        };
        window.changePage = function (delta) {
            state.page = Math.min(maxPage(), Math.max(1, state.page + Number(delta || 0)));
            load(true, true, true);
        };
        window.showPatternDetail = showDetail;
        window.closePatternModal = function (event) {
            if (!event || event.target === $('patternModal')) closeModal();
        };
        window.switchPatternTab = switchTab;
        window.copyPatternCode = copyPatternCode;
        window.consultPattern = consultPattern;
        window.toggleBasket = toggleBasket;
        window.clearBasket = clearBasket;
        window.openCompare = openCompare;
        window.closeCompare = closeCompare;
    }

    // bind() 里挂了 document 级监听（Esc / Tab 循环）。mount 被调用两次
    // 会重复挂同一批监听，Esc 一次触发两遍关闭逻辑。用一次性标记挡住。
    var bound = false;
    var historyListenerAdded = false;

    function mount() {
        var section = $('page-patterns');
        var modal = $('patternModal');
        if (!section) return;
        // ★ 幂等：选样条与对比层已挂到 body，重复 mount 会留下两个同 id 节点
        //   （document.getElementById 只返回第一个，旧的那个永远不会更新）。
        //   每次挂载前先清掉上次残留。
        Array.prototype.forEach.call(
            document.querySelectorAll('#plBasketBar, #plCompare'),
            function (node) {
                if (node.parentNode) node.parentNode.removeChild(node);
            });
        section.classList.add('pl-upgraded');
        // 保留网站原有的「纹样基因库」页头与导航语境，只替换页头下方的内容区。
        var originalHero = section.children[0] ? section.children[0].outerHTML : '';
        section.innerHTML = originalHero + TEMPLATE;
        if (modal) {
            // 原站把 #innovativeModal 误嵌套在 #patternModal 内；整体替换
            // innerHTML 会连带销毁「创新案例」详情弹窗，使创新标签页卡片
            // 与首页创新卡片点开即报错。先把它移到 body 保住这条链路。
            var innovModal = $('innovativeModal');
            if (innovModal && innovModal.parentNode === modal) {
                document.body.appendChild(innovModal);
            }
            modal.classList.add('pl-modal');
            modal.setAttribute('onclick', 'closePatternModal(event)');
            modal.setAttribute('aria-hidden', 'true');
            modal.innerHTML = MODAL_TEMPLATE;
        }
        // 对比弹窗独立挂到 body：不随 section 重建而消失，也不受弹窗层级影响。
        var staleCompare = $('plCompare');
        if (staleCompare && staleCompare.parentNode) staleCompare.parentNode.removeChild(staleCompare);
        var compareHolder = document.createElement('div');
        compareHolder.innerHTML = COMPARE_TEMPLATE;
        if (compareHolder.firstElementChild) {
            document.body.appendChild(compareHolder.firstElementChild);
        }
        // ★ 选样工具条也必须挂到 body：`#page-patterns` 有 tab 入场动画留下的
        //   transform，会让它成为 fixed 元素的包含块 —— 工具条会被定位到
        //   文档 3000+ px 处，实际就是「选了却看不到」。实测 rect.top=3386。
        var basketBar = $('plBasketBar');
        if (basketBar && basketBar.parentNode !== document.body) {
            document.body.appendChild(basketBar);
        }
        installOverrides();
        bind();
        readURLState();          // 必须早于 syncControls 与首次 load
        urlSync.enabled = true;
        state.ready = true;
        syncControls();
        renderActive();
        renderBasket();          // 恢复上次的选样（localStorage）
        loadFacets().then(function () {
            // 下拉选项是异步填充的；同步一次，把 URL 里恢复出来的筛选值
            // 重新落到真实存在的 <option> 上，否则「分享链接」会静默丢条件。
            syncControls();
            updateStats();
            return load(true);
        });
        // 支持 ?page=patterns 直达纹样库，便于商业选样链接与页面验收。
        if (new URLSearchParams(location.search).get('page') === 'patterns' &&
            typeof window.navigateTo === 'function') {
            setTimeout(function () { window.navigateTo('patterns', null); }, 0);
        }
    }

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', mount);
    } else {
        mount();
    }
})();
