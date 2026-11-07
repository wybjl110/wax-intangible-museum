/**
 * print3d-studio.js — 素染新章 · 3D 刻板工坊引擎
 *
 * 实现思路（纯前端，无后端依赖）：
 *   纹样位图 → 灰度化 → Otsu 双峰阈值 → Sobel 边缘增强 → 高斯平滑
 *   → 高度场重采样 → 细分平面位移成型 → 侧壁闭合 → 与木板基体合并
 *   → 程序化木纹材质 + 影棚布光 → 导出 STL（毫米单位，可直接 3D 打印）
 *
 * 依赖：three.module.js、OrbitControls.module.js（均为本地文件，经 importmap 解析）
 */
import * as THREE from 'three';
import { OrbitControls } from './OrbitControls.module.js';

(function (global) {
  'use strict';

  // ==================== 配置 ====================

  // 木质预设：颜色 + 纹理强度 + 粗糙度
  // ★★ base/grain 两色是「表面精美」的**主控旋钮**，比 bump/anisotropy 重要得多：
  //   材质参数只能决定「光怎么反射」，**颜色本身糊了、对比过强，任何物理参数都救不回来**。
  //   原来 grain 是 base 的 55%~60% 明度（如梨木 0x8A5F32 vs 0xC89B63），
  //   落到贴图上 `t` 稍大就整片饱和成深色 ⇒ 屏幕上是一条条**粗深条纹**，
  //   读起来像"油漆刷了几道"，而不是打磨过的木头（实测截图判读）。
  //   两处一起收：① grain 提到 base 的 ~78% 明度（纹理仍在，但不喧宾夺主）；
  //   ② base 整体提亮一档并降一点饱和（打磨过的浅色木料，不是深色油漆）。
  const WOODS = {
    pear:    { name: '梨木',   base: 0xDCB98C, grain: 0xB08A5E, rough: 0.62, bump: 0.28, ring: 0.55 },
    cherry:  { name: '樱桃木', base: 0xC08A62, grain: 0x94604A, rough: 0.58, bump: 0.32, ring: 0.75 },
    walnut:  { name: '胡桃木', base: 0x8E6A50, grain: 0x6A4C3A, rough: 0.66, bump: 0.38, ring: 0.9  },
    bamboo:  { name: '竹材',   base: 0xE0CE9E, grain: 0xBCA870, rough: 0.52, bump: 0.18, ring: 0.35 }
  };

  // ★ 平板的细节滑杆：**索引越大 = 越精细**（0 概括 → 4 极致精细）。
  //   原来这里是反向的（0 极致精细 → 4 概括），与立体的「网格精度」
  //   （0 快速 → 4 极致）**方向相反** —— 同一类控件在同一块面板里一边拖多边少，
  //   是最容易误操作的地方。现已统一成「越大越精细」。
  //   ⚠️ 索引方向变了，但**底层数组顺序没动**（它们与后端 from_tolerance 契约绑定），
  //      所以下面两张表都保持原顺序，靠 TOLERANCE_MAX - i 做换算。
  const TOLERANCE_LABEL = ['概括', '简练', '标准', '精细', '极致精细'];
  // 轮廓简化阈值（**越大越简**，与上面的索引顺序相反 —— 别动这两张表的顺序）
  const TOLERANCE_PX = [0.9, 1.4, 2.1, 3.2, 4.8];
  // UI 索引（0 概括 … 4 极致精细）→ 后端档位索引（0 极致精细 … 4 概括），互为反函数
  const TOLERANCE_FLIP = [4, 3, 2, 1, 0];

  // ---------- 立体工件 ----------
  // 精度档位中文名，与后端 SOLID_SEG_BY_QUALITY（48/72/96/128/160）一一对应。
  // ★ 与平板的 TOLERANCE_LABEL 用**同一套词**（概括/简练/标准/精细/极致精细），
  //   方向也一致（索引越大＝越精细）。原来立体这边是「快速/较快/…/极致」，
  //   平板那边是「极致精细/…/概括」—— 同一个概念两种词、两种方向。
  const QUALITY_LABEL = ['概括', '简练', '标准', '精细', '极致精细'];
  // 界面上浮雕深度用 mm，后端接口用 cm —— 只在这两个常量处换算，避免各处各写一遍。
  const RELIEF_MM_TO_CM = 0.1;

  // 后端不可达时的兜底造型清单。
  // ⚠️ 这里**只在后端拿不到注册表时**使用，且仅用于渲染「可选项 + 参数控件」，
  //    让用户能看到界面、能得到明确报错；真正的模型生成一律走后端。
  //    默认值刻意与后端注册表逐字对齐 —— 一旦后端改了造型，会立刻在生成时报错，
  //    而不是悄悄按旧参数跑出一份不同的东西。
  // ★ 每条还带一个 group（品类）—— 后端 SOLID_SHAPES 里的同名字段，
  //   用来把下拉分成 <optgroup>。**与 family 是两回事**，见 FALLBACK_SHAPE_GROUPS 上方说明。
  const FALLBACK_SHAPES = [
    { key: 'vase', name: '花瓶', family: 'lathe', group: 'vessel', desc: '回转体花瓶，带内腔，可插花或单独作摆件',
      defaults: { height: 12.0, size: 3.0, belly: 1.36, neck: 0.46, wall: 0.35 },
      ranges: { height: [6, 30], size: [1.5, 6], belly: [1.05, 1.9], neck: [0.22, 0.85], wall: [0.1, 0.9] },
      labels: { height: '总高 cm', size: '底径 cm', belly: '腹径比', neck: '颈径比', wall: '壁厚 cm' } },
    { key: 'lantern', name: '灯笼', family: 'lathe', group: 'ritual', desc: '鼓形灯笼（灯罩），中段鼓、上下收口',
      defaults: { height: 10.0, size: 3.2, belly: 1.42, neck: 0.34, wall: 0.30 },
      ranges: { height: [5, 26], size: [1.5, 6], belly: [1.1, 1.95], neck: [0.18, 0.8], wall: [0.1, 0.9] },
      labels: { height: '总高 cm', size: '腰径 cm', belly: '鼓腹比', neck: '收口比', wall: '壁厚 cm' } },
    { key: 'censer', name: '香炉', family: 'lathe', group: 'ritual', desc: '浅碗形香炉，圈足收窄、口径外撇',
      defaults: { height: 5.0, size: 3.6, belly: 1.30, neck: 1.05, wall: 0.32 },
      ranges: { height: [2.5, 14], size: [1.5, 7], belly: [1.0, 1.7], neck: [0.72, 1.35], wall: [0.1, 0.9] },
      labels: { height: '总高 cm', size: '足径 cm', belly: '腹径比', neck: '口径比', wall: '壁厚 cm' } },
    { key: 'flower', name: '立体花', family: 'lathe', group: 'decor', desc: '花瓣式圆雕花：外缘随角度起伏成瓣',
      defaults: { height: 9.0, size: 2.6, belly: 1.85, neck: 0.30, wall: 0.30, petals: 8, petalDepth: 0.22 },
      ranges: { height: [4, 24], size: [1.2, 6], belly: [1.05, 2.6], neck: [0.18, 0.85], wall: [0.1, 0.9],
                petals: [5, 16], petalDepth: [0.05, 0.45] },
      labels: { height: '总高 cm', size: '花心径 cm', belly: '花瓣展开', neck: '收口比',
                petals: '花瓣数', petalDepth: '瓣深比', wall: '壁厚 cm' } },
    { key: 'tower', name: '多层塔', family: 'stack', group: 'decor', desc: '层叠楼阁：塔身 + 飞檐 + 塔刹，可 2~5 层',
      defaults: { height: 18.0, size: 2.4, tiers: 3, sides: 4, eave: 1.55, taper: 0.90 },
      ranges: { height: [8, 40], size: [1.2, 6], tiers: [2, 5], sides: [4, 8],
                eave: [1.05, 2.1], taper: [0.72, 1.0] },
      labels: { height: '总高 cm', size: '塔身底径 cm', tiers: '层数', sides: '面数',
                eave: '飞檐外挑', taper: '收分比' } },
    { key: 'medallion', name: '圆雕盘', family: 'plate', group: 'decor', desc: '轮廓可选圆/菱/花瓣/六方/剪影图，正反两面粉状浮雕',
      defaults: { size: 4.0, thickness: 1.2, outline: 'circle', edge: 0.30 },
      ranges: { size: [1.5, 7], thickness: [0.4, 3], edge: [0.15, 0.6] },
      labels: { size: '外接径 cm', thickness: '板厚 cm', edge: '边缘厚度比', outline: '轮廓' } },
    { key: 'figure', name: '人物', family: 'figure', group: 'person',
      desc: '立像人物立体像：瓜子脸 + 立领对襟长衫（盘扣、滚边）+ 裤装鞋，可加花头饰',
      defaults: { height: 16.0, size: 2.45, head: 0.145, legs: 0.515, chubby: 1.0, arms: 1.0, hat: 0, face: 'oval' },
      ranges: { height: [8, 40], size: [1.4, 6], head: [0.13, 0.30], legs: [0.20, 0.56],
                chubby: [0.72, 1.3], arms: [0.55, 1.45], hat: [0, 1],
                face: ['oval', 'round'],
                // ⚠️ 这四个是**字符串枚举**，前端据此渲染 <select>；
                //    漏掉 ranges 时下拉就没有取值来源（守卫会判漂移）。
                hair: ['bob', 'long', 'curly', 'tied'],
                cloth: ['changshan', 'shirt', 'jacket', 'apron'],
                pants: ['straight', 'wide', 'taper'],
                shoe: ['round', 'sneaker', 'boot'] },
      labels: { height: '总高 cm', size: '肩半宽 cm', head: '头身比（头高/总高）',
                legs: '腿长比', chubby: '胖瘦比', arms: '手臂外展', hat: '花头饰',
                face: '脸型', hair: '发型', cloth: '服装款式',
                pants: '裤型', shoe: '鞋型' } },
    // ⚠️ 每条造型条目的 defaults/ranges/labels 必须与 board_engine.py 的
    //    SOLID_SHAPES **逐字一致** —— 这份是后端不可达时的离线兜底，漂了就出现
    //    「后端在线是一种样、断网是另一种样」的两副面孔，且两边都是合法数据、
    //    **不报任何错**。守卫：.workbuddy/tmp/verify_shape_fallback.js
    // ★ doll 是独立造型（不是 figure 的参数组合）：长相差异在后端的
    //   第二模型/doll_style.py::STYLE_DOLL 风格表里（超大圆眼/侧分刘海/圆头）。
    { key: 'doll', name: '玩偶', family: 'figure', group: 'person',
      desc: '玩偶摆件：Q 版大头 + 圆脸娃娃眼 + 中式对襟上衣 + 阔腿裤 + 厚底运动鞋，可加花头饰',
      // ★★ 已与 第二模型/doll_style.py::DOLL_DEFAULTS 及后端注册表对齐
      //   （原先这份写的是 size 2.30 / head 0.15 / legs 0.515，早就过期了）。
      defaults: { height: 15.0, size: 2.62, head: 0.300, legs: 0.440,
                  chubby: 1.08, arms: 1.0, hat: 1, face: 'round',
                  hair: 'bob', cloth: 'shirt', pants: 'wide', shoe: 'sneaker' },
      ranges: { height: [8, 40], size: [1.4, 6], head: [0.15, 0.34], legs: [0.20, 0.56],
                chubby: [0.72, 1.3], arms: [0.55, 1.45], hat: [0, 1],
                face: ['oval', 'round'],
                hair: ['bob', 'long', 'curly', 'tied'],
                cloth: ['changshan', 'shirt', 'jacket', 'apron'],
                pants: ['straight', 'wide', 'taper'],
                shoe: ['round', 'sneaker', 'boot'] },
      labels: { height: '总高 cm', size: '肩半宽 cm', head: '头身比（头高/总高）',
                legs: '腿长比', chubby: '胖瘦比', arms: '手臂外展', hat: '花头饰',
                face: '脸型', hair: '发型', cloth: '服装款式',
                pants: '裤型', shoe: '鞋型' } },
    // 「按图生成」：把上传图的明暗主体挤成整个实体（不是把图贴在造型表面）。
    //   pick 是**字符串枚举**，前端据此渲染 <select>，取值范围来自 ranges.pick。
    { key: 'image', name: '按图生成', family: 'image', group: 'fromImage',
      desc: '上传任意图片 → 提取主体轮廓 → 按图上明暗挤成平躺朝上的真三维实体（图案浮在方形基板上，可打印 / 可导出 STL）',
      defaults: { size: 4.0, thickness: 1.8, edge: 0.30, pick: 'auto' },
      ranges: { size: [1.5, 10], thickness: [0.6, 6], edge: [0.1, 0.6],
                pick: ['auto', 'bright', 'dark'] },
      labels: { size: '外接边 cm', thickness: '浮雕厚 cm', edge: '边缘厚度比', pick: '取主体' } },
    { key: 'bowl', name: '碗', family: 'lathe', group: 'vessel', desc: '敞口浅碗：厚壁、圈足，谷物/汤品容器',
      defaults: { height: 6.0, size: 5.0, belly: 1.02, neck: 1.10, wall: 0.28 },
      ranges: { height: [3, 16], size: [2.5, 12], belly: [0.9, 1.2], neck: [0.85, 1.25], wall: [0.18, 0.5] },
      labels: { height: '高 cm', size: '口径 cm', belly: '鼓腹比', neck: '口径比', wall: '壁厚 cm' } },
    { key: 'cup', name: '杯', family: 'lathe', group: 'vessel', desc: '直筒敞口杯：微鼓杯身 + 加厚杯沿 + 杯底圈足',
      defaults: { height: 9.5, size: 4.0, belly: 0.94, neck: 1.02, wall: 0.24 },
      ranges: { height: [4, 20], size: [2, 9], belly: [0.8, 1.2], neck: [0.85, 1.25], wall: [0.15, 0.45] },
      labels: { height: '高 cm', size: '口径 cm', belly: '鼓腹比', neck: '口径比', wall: '壁厚 cm' } },
    { key: 'teapot', name: '茶壶', family: 'lathe', group: 'vessel', desc: '圆腹茶壶：短颈 + 圆口 + 球形盖钮（回转体做不出壶嘴与把手，这里只有壶身；需要完整壶型请走 3D 建模软件）',
      defaults: { height: 10.0, size: 4.6, belly: 1.12, neck: 0.62, wall: 0.26 },
      ranges: { height: [5, 22], size: [2.5, 11], belly: [0.85, 1.35], neck: [0.45, 0.95], wall: [0.15, 0.45] },
      labels: { height: '高 cm', size: '最大径 cm', belly: '鼓腹比', neck: '收颈比', wall: '壁厚 cm' } },
    { key: 'drum', name: '鼓', family: 'lathe', group: 'ritual', desc: '两头鼓腹腰身小鼓：两端蒙面，中间束腰',
      defaults: { height: 8.0, size: 3.6, belly: 1.06, neck: 0.94, wall: 0.30 },
      ranges: { height: [3, 20], size: [2, 12], belly: [0.8, 1.3], neck: [0.7, 1.15], wall: [0.2, 0.6] },
      labels: { height: '高 cm', size: '鼓面径 cm', belly: '腰身比', neck: '两端外张比', wall: '鼓壁厚 cm' } },
    { key: 'stele', name: '牌位', family: 'lathe', group: 'ritual', desc: '立式纪念牌：上收的碑身 + 鼓腹底座，牌面可刻字',
      defaults: { height: 16.0, size: 5.0, belly: 1.0, neck: 0.86, wall: 0.9 },
      ranges: { height: [8, 40], size: [2.5, 14], belly: [0.8, 1.2], neck: [0.65, 1.1], wall: [0.5, 2.5] },
      labels: { height: '高 cm', size: '碑宽 cm', belly: '碑身收分', neck: '圆首半径比', wall: '碑厚 cm' } },
    { key: 'plate', name: '盘', family: 'lathe', group: 'vessel', desc: '浅口大盘：宽平盘底 + 大半径浅腹 + 圆唇边，承托用',
      defaults: { height: 3.2, size: 12.0, belly: 1.04, neck: 0.98, wall: 0.22 },
      ranges: { height: [1.2, 8], size: [6, 30], belly: [0.88, 1.16], neck: [0.82, 1.12], wall: [0.1, 0.5] },
      labels: { height: '盘高 cm', size: '口径 cm', belly: '盘腹比', neck: '唇边比', wall: '壁厚 cm' } },
    { key: 'pot', name: '花盆', family: 'lathe', group: 'vessel', desc: '上宽下窄花盆：喇叭口沿 + 收腰盆身 + 底托圈足，可种花',
      defaults: { height: 10.0, size: 7.0, belly: 1.06, neck: 1.22, wall: 0.30 },
      ranges: { height: [4, 24], size: [3, 16], belly: [0.85, 1.25], neck: [1.05, 1.45], wall: [0.15, 0.6] },
      labels: { height: '高 cm', size: '盆口径 cm', belly: '盆身外张比', neck: '口沿外翻比', wall: '壁厚 cm' } }
  ];
  // ★★ group（品类）与 family（几何生成器）是**两个维度**，不能互相顶替：
  //   family 决定 UV 走向与木纹方向（_applyMaterial 按它选 turned / straight），
  //     16 个造型里 11 个都是 lathe —— 按 family 分组等于「一组 11 项」，等于没分；
  //     而且「回转体 / 层叠楼阁」是工程术语，用户读不出「这是什么」。
  //   group 是用户心智里的品类（「我要做一个碗」），只用于下拉分组。
  // 所以两者都留着：改 family 会静默改变贴图方向，删 group 下拉就退回平铺。
  // 权威来源是后端 /api/solid/shapes 的 groups（**有序**），这里只是离线兜底。
  const FALLBACK_SHAPE_GROUPS = [
    { key: 'vessel', label: '器皿' },
    { key: 'decor', label: '陈设' },
    { key: 'ritual', label: '礼器' },
    { key: 'person', label: '人物' },
    { key: 'fromImage', label: '按图生成' },
  ];
  const FALLBACK_OUTLINE_LABELS = {
    circle: '圆形', rhombus: '菱形', lotus: '莲花', hex: '六方', upload: '剪影图（用上传图轮廓）'
  };
  // 「按图生成」的取主体枚举中文名。同样来自后端（/api/solid/shapes.pickLabels），
  // 这里只是离线兜底 —— 两处都是「值与名分离」，别在前端再写一份映射。
  const FALLBACK_PICK_LABELS = {
    auto: '自动判断', bright: '亮部是主体（白底/浅底图）', dark: '暗部是主体（黑底/剪影图）'
  };
  // 人物/玩偶的**脸型**枚举中文名。同样来自后端（/api/solid/shapes.faceLabels），
  // 这里只是离线兜底 —— 第三张枚举表，值与名依然分离（别在前端再写第四份映射）。
  const FALLBACK_FACE_LABELS = {
    oval: '瓜子脸（颧骨最宽、下颌收窄）', round: '圆脸（颧骨与下颌等宽、整体柔和）'
  };

  const BOARD_THICKNESS = 1.8;   // 木板厚度 cm
  const MAX_GRID = 420;          // 位图最大边长，控制计算量

  // ---------- 3D 预览区缩放 ----------
  // 以「自适应取景」为 100% 基准，用户可在 [35%, 250%] 之间自由缩放。
  // 基准距离**不写死**：按板件包围盒在画面里的实际投影占比反解，
  // 这样换尺寸（10/15/20/30cm）、切视角（3D/俯视）、进出全屏（视口比例变化）
  // 都能重新把模型框满，不必为每种情形各调一个魔法数字。
  const ZOOM_PCT_MIN = 35;       // 最小缩放（画面里模型最小）
  const ZOOM_PCT_MAX = 250;      // 最大缩放（画面里模型最大）
  const ZOOM_FIT_SPAN = 0.92;    // 自适应取景时，模型包围盒投影占画面的比例

  // 上传后端时的图像分辨率上限。
  // 必须与 board_engine.image_to_height(max_side=) 对齐：后端收到更大的图
  // 第一件事就是缩到 1024，多出来的像素纯属白跑 ——
  // 实测 3466×3466 原图按原尺寸编码 PNG 要 168ms / 5.1MB，缩到 1024 后
  // 约 40ms / 1MB 量级，而后端重采样结果一致。
  // 另：后端对 JPEG 才有 im.draft() 快速缩放，而我们传的是 PNG，
  // 原尺寸 PNG 会被整幅解码进内存再缩，白白多占几十 MB。
  const UPLOAD_MAX_SIDE = 1024;

  // ==================== 后端接口寻址 ====================
  // 页面可能被**静态服务器**伺服（用户常用 VS Code Live Server，默认 5500），
  // 此时同源 /api/* 一律返回 404 text/html，请求根本没到过后端 —— 这正是
  // 历史上「接口稳定性怎么这么差」的真实成因。全站接口因此统一走页面级
  // apiUrl()（由 index.html 的 resolveApiBase() 在加载时探测并缓存后端基址）。
  //
  // 本模块是 ES Module，index.html 里那几个是**经典脚本顶层函数声明**，
  // 会挂到全局作用域，模块里可直接引用。这里只做「有则复用、无则退回同源」
  // 的一层薄封装，**绝不另写一套寻址逻辑**，否则两边必然漂移。
  // 无页面环境（如离线几何 harness）时退回同源相对路径，保持原有行为。
  const hasPageApi = () => typeof apiUrl === 'function';
  const api = (path) => (hasPageApi() ? apiUrl(path) : path);
  // 透传参数：resolveApiBase(force) 只在**上一次探测失败**时才清缓存重探，
  // 正常路径不会因此多打一次请求。这里必须把参数传下去，否则「重试连接」拿到的
  // 还是那份失败缓存 —— 表现为「点了重试还是连不上」。
  const resolveApi = (...a) => (typeof resolveApiBase === 'function'
    ? resolveApiBase(...a) : Promise.resolve(null));

  /** 读 JSON 响应体：复用页面级 readJsonResponse（会把状态码/字节数一并报出）。 */
  const readJson = (r) => (typeof readJsonResponse === 'function'
    ? readJsonResponse(r)
    : r.text().then(t => {
        try { return JSON.parse(t); } catch (e) { return { __error: 'HTTP ' + r.status }; }
      }));

  /**
   * 非 2xx 时构造带病因的错误对象。
   * 不能只抛一句 'HTTP 404' —— 静态服务器把 /api/* 打成 404 text/html 时，
   * 真正原因是「这个地址不是本项目后端」，光看状态码根本指不出来。
   */
  async function httpError(r) {
    let body = '';
    try { body = (await r.text()).slice(0, 120).replace(/\s+/g, ' '); } catch (e) { /* 忽略 */ }
    const ctype = r.headers.get('content-type') || '未知类型';
    const mismatch = ctype.toLowerCase().indexOf('json') === -1;
    const err = new Error('HTTP ' + r.status + '（' + ctype + '）'
      + (mismatch ? '—— 该地址没有本项目接口，说明它不是 start_server.bat 启动的后端' : '')
      + (body ? '：' + body : ''));
    err.status = r.status;
    err.apiMismatch = mismatch;
    return err;
  }

  // ==================== 图像处理工具 ====================

  /**
   * 把图片加载进离屏 canvas 并做归一化（限制最大边长）
   * @param {HTMLImageElement} img
   * @param {number} [maxSide] 最大边长；默认 MAX_GRID（前端逐像素计算用）。
   *        上传后端时应传 UPLOAD_MAX_SIDE，理由见该常量注释。
   */
  function imageToCanvas(img, maxSide) {
    const iw = img.naturalWidth || img.width;
    const ih = img.naturalHeight || img.height;
    if (!iw || !ih) return null;
    const limit = maxSide || MAX_GRID;
    const scale = Math.min(1, limit / Math.max(iw, ih));
    const w = Math.max(1, Math.round(iw * scale));
    const h = Math.max(1, Math.round(ih * scale));
    const cv = document.createElement('canvas');
    cv.width = w;
    cv.height = h;
    const ctx = cv.getContext('2d', { willReadFrequently: true });
    ctx.imageSmoothingEnabled = true;
    ctx.imageSmoothingQuality = 'high';
    ctx.drawImage(img, 0, 0, w, h);
    return cv;
  }

  /** Image → PNG Blob（供上传后端）。
   * 默认按 UPLOAD_MAX_SIDE 归一，与后端重采样上限一致。 */
  function imageToBlob(img, maxSide) {
    return new Promise((res, rej) => {
      const cv = imageToCanvas(img, maxSide === undefined ? UPLOAD_MAX_SIDE : maxSide);
      if (!cv) return rej(new Error('图片尺寸为 0'));
      cv.toBlob(b => (b ? res(b) : rej(new Error('图片编码失败'))), 'image/png');
    });
  }

  /** 触发浏览器下载 */
  function downloadBlob(blob, filename) {
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    // 延迟释放，避免下载被中断
    setTimeout(() => URL.revokeObjectURL(url), 2000);
  }

  /**
   * 纹样图转高度场。
   * 豆染纹样多为「深底浅花」，浅色区域=图案线。这里用灰度 + 自适应对比，
   * 输出 0~1 的 Float32Array，1 表示图案线（要刻/要凸起）。
   */
  function buildHeightField(canvas) {
    const w = canvas.width, h = canvas.height;
    const ctx = canvas.getContext('2d', { willReadFrequently: true });
    const data = ctx.getImageData(0, 0, w, h).data;
    const gray = new Float32Array(w * h);

    // 1) 转灰度 + Otsu 自动阈值（区分底色与花纹）
    let sum = 0;
    for (let i = 0, p = 0; i < data.length; i += 4, p++) {
      const g = 0.299 * data[i] + 0.587 * data[i + 1] + 0.114 * data[i + 2];
      gray[p] = g;
      sum += g;
    }
    const mean = sum / (w * h);

    const hist = new Float64Array(256);
    for (let p = 0; p < gray.length; p++) hist[gray[p] | 0]++;
    const total = gray.length;
    let sumAll = 0;
    for (let t = 0; t < 256; t++) sumAll += t * hist[t];
    let sumB = 0, wB = 0, best = -1, thrIdx = 128;
    for (let t = 0; t < 256; t++) {
      wB += hist[t];
      if (!wB) continue;
      const wF = total - wB;
      if (!wF) break;
      sumB += t * hist[t];
      const mB = sumB / wB, mF = (sumAll - sumB) / wF;
      const between = wB * wF * (mB - mF) * (mB - mF);
      if (between > best) { best = between; thrIdx = t; }
    }

    // 关键修正：Otsu 求得的是分割桶的下标，若直接用作阈值会正好落在某一侧的峰上
    // （极端情况整幅图被判定为同一侧，高度场归零）。这里向两侧扩展找到真正的双峰，
    // 取两峰之间的谷底中点作为阈值。
    let lo = thrIdx, hi = thrIdx;
    while (lo > 0 && hist[lo] === 0) lo--;
    while (hi < 255 && hist[hi] === 0) hi++;
    // 峰值：两侧各取最高桶
    let loPeak = lo, hiPeak = hi;
    for (let t = lo; t >= 0; t--) { if (hist[t] > 0) { loPeak = t; break; } }
    for (let t = hi; t < 256; t++) { if (hist[t] > 0) { hiPeak = t; break; } }
    const thr = loPeak < hiPeak
      ? Math.round((loPeak + hiPeak) / 2)
      : Math.round(mean);

    // 2) 判定哪一侧是花纹：比较两侧的边缘密度（细节量）
    //    花纹区特征更丰富、边界更密集；纯色底料区梯度接近 0。
    //    这比单纯看像素占比稳健，避免 50/50 边缘情况误判。
    const at = (x, y) => gray[Math.min(h - 1, Math.max(0, y)) * w + Math.min(w - 1, Math.max(0, x))];
    let brightEdge = 0, darkEdge = 0, brightN = 0, darkN = 0;
    const step = Math.max(1, Math.round(Math.min(w, h) / 160));
    for (let y = 0; y < h; y += step) {
      for (let x = 0; x < w; x += step) {
        const gx = -at(x - 1, y) + at(x + 1, y);
        const gy = -at(x, y - 1) + at(x, y + 1);
        const mag = Math.sqrt(gx * gx + gy * gy);
        if (at(x, y) > thr) { brightEdge += mag; brightN++; }
        else { darkEdge += mag; darkN++; }
      }
    }
    const brightDens = brightN ? brightEdge / brightN : 0;
    const darkDens = darkN ? darkEdge / darkN : 0;
    const patternIsBright = brightDens >= darkDens;

    // 3) 生成归一化高度场：花纹处接近 1，底料区接近 0
    const field = new Float32Array(w * h);
    for (let p = 0; p < gray.length; p++) {
      const g = gray[p];
      let v;
      if (patternIsBright) v = (g - thr) / (255 - thr || 1);
      else v = (thr - g) / (thr || 1);
      field[p] = Math.max(0, Math.min(1, v));
    }

    // 4) Sobel 边缘增强：让花纹边界锐利，避免整块糊成一片
    const edge = new Float32Array(w * h);
    const atG = (x, y) => field[Math.min(h - 1, Math.max(0, y)) * w + Math.min(w - 1, Math.max(0, x))];
    for (let y = 0; y < h; y++) {
      for (let x = 0; x < w; x++) {
        const gx =
          -atG(x - 1, y - 1) + atG(x + 1, y - 1) +
          -2 * atG(x - 1, y) + 2 * atG(x + 1, y) +
          -atG(x - 1, y + 1) + atG(x + 1, y + 1);
        const gy =
          -atG(x - 1, y - 1) - 2 * atG(x, y - 1) - atG(x + 1, y - 1) +
          atG(x - 1, y + 1) + 2 * atG(x, y + 1) + atG(x + 1, y + 1);
        const mag = Math.sqrt(gx * gx + gy * gy);
        edge[y * w + x] = Math.min(1, mag * 1.4);
      }
    }

    // 5) 融合：填充体(让花纹有肉厚) + 边缘(细节锐利)
    const out = new Float32Array(w * h);
    for (let p = 0; p < out.length; p++) {
      out[p] = Math.min(1, field[p] * 0.75 + edge[p] * 0.85);
    }
    // 兜底：若融合后几乎全零（图过于均匀），回退到纯边缘场
    let peak = 0;
    for (let p = 0; p < out.length; p++) if (out[p] > peak) peak = out[p];
    if (peak < 0.02) {
      for (let p = 0; p < out.length; p++) out[p] = edge[p];
    }
    return { data: out, w, h, threshold: thr, patternIsBright: patternIsBright };
  }

  /** 3x3 高斯模糊（可迭代），用于平滑毛刺 */
  function blur(src, w, h, iterations) {
    let a = src;
    let b = new Float32Array(w * h);
    for (let it = 0; it < iterations; it++) {
      for (let y = 0; y < h; y++) {
        for (let x = 0; x < w; x++) {
          let s = 0, n = 0;
          for (let dy = -1; dy <= 1; dy++) {
            for (let dx = -1; dx <= 1; dx++) {
              const nx = x + dx, ny = y + dy;
              if (nx < 0 || ny < 0 || nx >= w || ny >= h) continue;
              const wgt = (dx === 0 && dy === 0) ? 4 : (dx === 0 || dy === 0) ? 2 : 1;
              s += a[ny * w + nx] * wgt;
              n += wgt;
            }
          }
          b[y * w + x] = s / n;
        }
      }
      const t = a; a = b; b = t;
    }
    return a;
  }

  /**
   * Marching Squares：把二值场中指定阈值的等值线抽成闭合折线段。
   * 返回 [[x,y,x,y,...], ...]，坐标为像素格。
   */
  function marchingSquares(field, w, h, iso) {
    const segs = [];
    // 每格4角：0=TL 1=TR 2=BR 3=BL；值 >= iso 记为 1
    const idx = (x, y) => y * w + x;
    const lerp = (x0, y0, v0, x1, y1, v1) => {
      const t = Math.abs(v1 - v0) < 1e-9 ? 0.5 : (iso - v0) / (v1 - v0);
      return [x0 + (x1 - x0) * t, y0 + (y1 - y0) * t];
    };

    for (let y = 0; y < h - 1; y++) {
      for (let x = 0; x < w - 1; x++) {
        const vTL = field[idx(x, y)],     vTR = field[idx(x + 1, y)];
        const vBR = field[idx(x + 1, y + 1)], vBL = field[idx(x, y + 1)];
        let code = 0;
        if (vTL >= iso) code |= 8;
        if (vTR >= iso) code |= 4;
        if (vBR >= iso) code |= 2;
        if (vBL >= iso) code |= 1;
        if (code === 0 || code === 15) continue;

        const top    = () => lerp(x, y,     vTL, x + 1, y,     vTR);
        const right  = () => lerp(x + 1, y, vTR, x + 1, y + 1, vBR);
        const bottom = () => lerp(x, y + 1, vBL, x + 1, y + 1, vBR);
        const left   = () => lerp(x, y,     vTL, x,     y + 1, vBL);

        switch (code) {
          case 1: case 14: segs.push([left(), bottom()]); break;
          case 2: case 13: segs.push([bottom(), right()]); break;
          case 3: case 12: segs.push([left(), right()]);   break;
          case 4: case 11: segs.push([top(), right()]);    break;
          case 6: case 9:  segs.push([top(), bottom()]);  break;
          case 7: case 8:  segs.push([left(), top()]);     break;
          // 鞍点（case 5 / 10）：按中心值决定连法
          case 5:
            if ((vTL + vTR + vBR + vBL) / 4 >= iso) {
              segs.push([left(), top()]); segs.push([bottom(), right()]);
            } else {
              segs.push([left(), bottom()]); segs.push([top(), right()]);
            }
            break;
          case 10:
            if ((vTL + vTR + vBR + vBL) / 4 >= iso) {
              segs.push([left(), bottom()]); segs.push([top(), right()]);
            } else {
              segs.push([left(), top()]); segs.push([bottom(), right()]);
            }
            break;
        }
      }
    }
    return segs;
  }

  /** 把散乱线段串成闭合折线 */
  function stitch(segments, epsilon) {
    if (!segments.length) return [];
    const KEY = p => (Math.round(p[0] / epsilon) * 100000 + Math.round(p[1] / epsilon));
    const map = new Map();
    segments.forEach((s, i) => {
      [s[0], s[1]].forEach(p => {
        const k = KEY(p);
        if (!map.has(k)) map.set(k, []);
        map.get(k).push(i);
      });
    });

    const used = new Array(segments.length).fill(false);
    const loops = [];

    for (let i = 0; i < segments.length; i++) {
      if (used[i]) continue;
      used[i] = true;
      const pts = [segments[i][0], segments[i][1]];

      // 向前延伸
      for (let dir = 0; dir < 2; dir++) {
        for (;;) {
          const end = dir === 0 ? pts[pts.length - 1] : pts[0];
          const cand = map.get(KEY(end)) || [];
          let next = -1;
          for (const ci of cand) if (!used[ci]) { next = ci; break; }
          if (next === -1) break;
          used[next] = true;
          const s = segments[next];
          const nearA = dist2(s[0], end) <= dist2(s[1], end) ? 0 : 1;
          const newPt = s[1 - nearA];
          if (dir === 0) pts.push(newPt); else pts.unshift(newPt);
        }
      }

      if (pts.length > 6) {
        // 去除首尾重复点
        if (dist2(pts[0], pts[pts.length - 1]) < epsilon * epsilon) pts.pop();
        const area = polyArea(pts);
        if (Math.abs(area) > epsilon * epsilon * 12) {
          loops.push({ pts, area });
        }
      }
    }
    return loops;
  }

  function dist2(a, b) {
    const dx = a[0] - b[0], dy = a[1] - b[1];
    return dx * dx + dy * dy;
  }

  /** 有符号面积（正=逆时针） */
  function polyArea(pts) {
    let a = 0;
    for (let i = 0, j = pts.length - 1; i < pts.length; j = i++) {
      a += (pts[j][0] * pts[i][1] - pts[i][0] * pts[j][1]);
    }
    return a / 2;
  }

  /** 道格拉斯-普克抽稀 */
  function simplify(pts, tol) {
    if (pts.length < 3) return pts;
    const keep = new Uint8Array(pts.length);
    keep[0] = keep[pts.length - 1] = 1;
    const stack = [[0, pts.length - 1]];

    while (stack.length) {
      const [s, e] = stack.pop();
      let maxD = -1, idx = -1;
      const [x1, y1] = pts[s], [x2, y2] = pts[e];
      const dx = x2 - x1, dy = y2 - y1;
      const len2 = dx * dx + dy * dy;

      for (let i = s + 1; i < e; i++) {
        const [px, py] = pts[i];
        let d;
        if (len2 === 0) {
          d = Math.hypot(px - x1, py - y1);
        } else {
          const t = Math.max(0, Math.min(1, ((px - x1) * dx + (py - y1) * dy) / len2));
          d = Math.hypot(px - (x1 + t * dx), py - (y1 + t * dy));
        }
        if (d > maxD) { maxD = d; idx = i; }
      }
      if (maxD > tol && idx > 0) {
        keep[idx] = 1;
        stack.push([s, idx], [idx, e]);
      }
    }

    const out = [];
    for (let i = 0; i < pts.length; i++) if (keep[i]) out.push(pts[i]);
    return out;
  }

  /**
   * 纹样图 → 一体式阴刻刻板（THREE.BufferGeometry）
   *
   * 工艺原理（对齐真实蜡染刻板）：纹样向下凹陷 = 阴刻。
   * 凹槽处不上蜡 → 布料染成靛蓝；凸起的未刻部分蘸蜡 → 保持白花。
   *
   * 几何构成（合并为单一闭合实体，导出即一个完整 STL）：
   *   1. 顶面  boardW×boardD，纹样处向下凹陷 -depth×h
   *   2. 侧壁  顶面四周 → 底面（四周留margin，边缘必然回落到 y=0）
   *   3. 底面  完整平板 y = -thickness
   *
   * 关键设计：凹陷量在四周 margin 内用 smoothstep 衰减到 0，
   * 保证边界处顶面与侧壁无缝衔接，不会出现破面或台阶。
   */
  function buildReliefGeometry(heightData, w, h, opts) {
    const seg = opts.segments || 200;        // 顶面网格分段
    const reliefDepth = opts.depth || 0.25;  // 刻纹深度 cm（阴刻为向下）
    const baseThick = opts.thick || BOARD_THICKNESS;
    const layerMix = opts.layerMix !== undefined ? opts.layerMix : 0.5;
    const boardW = opts.boardW, boardD = opts.boardD;
    const margin = opts.margin !== undefined ? opts.margin : 0.075; // 四周未刻留边比例

    // ---- 1. 高度场重采样到 seg×seg ----
    const n = seg + 1;
    const hs = new Float32Array(n * n);
    for (let y = 0; y < n; y++) {
      const sy = Math.min(h - 1, Math.floor(y * h / seg));
      for (let x = 0; x < n; x++) {
        const sx = Math.min(w - 1, Math.floor(x * w / seg));
        hs[y * n + x] = heightData[sy * w + sx];
      }
    }

    // ---- 2. 顶面：阴刻凹陷 ----
    const topGeo = new THREE.PlaneGeometry(boardW, boardD, seg, seg);
    topGeo.rotateX(-Math.PI / 2);   // 法线朝 +Y
    const pos = topGeo.attributes.position;
    const uv = topGeo.attributes.uv;
    const heights = new Float32Array(pos.count);

    for (let i = 0; i < pos.count; i++) {
      const u = uv.getX(i), v = uv.getY(i);
      const gx = Math.min(seg, Math.round(u * seg));
      const gy = Math.min(seg, Math.round(v * seg));
      const hv = hs[gy * n + gx];

      // 边缘衰减：距板边越近 → 凹陷越浅，保证边界回到 y=0 与侧壁衔接
      const ex = Math.min(u, 1 - u) / margin;      // 0(板边) ~ 1(安全区)
      const ez = Math.min(v, 1 - v) / margin;
      const edge = Math.min(1, Math.min(ex, ez));
      const falloff = edge * edge * (3 - 2 * edge); // smoothstep，边缘一阶导为 0 → 无折角

      // 阴刻：向下凹陷。层次混合让深浅错落更自然
      const depth = hv * reliefDepth * (1 - layerMix + hv * layerMix);
      heights[i] = -depth * falloff;
      pos.setY(i, -depth * falloff);
    }
    topGeo.computeVertexNormals();

    // ---- 3. 侧壁：直接复用顶面边界顶点（保证模型严格闭合，无破面）----
    // 关键：上缘不新建顶点，而是直接引用顶面的边界索引。
    // 若新建同位置顶点，两组顶点索引不同 → 边界边只被用 1 次 → 模型不封闭、STL 不可打印。
    const ring = [];
    for (let x = 0; x < n; x++) ring.push(x);                       // 前边 v=0
    for (let y = 1; y < n; y++) ring.push(y * n + (n - 1));         // 右边 u=1
    for (let x = n - 2; x >= 0; x--) ring.push((n - 1) * n + x);   // 后边 v=1
    for (let y = n - 2; y >= 1; y--) ring.push(y * n);             // 左边 u=0

    // =====================================================================
    // 直接自建完整几何（顶面 + 侧壁 + 底面），共享边界顶点
    // 不复用 PlaneGeometry/mergeGeometries —— 因为侧壁必须与顶面共用
    // 边界顶点才能构成严格闭合流形（否则 STL 切片时会出现开放边）。
    // =====================================================================
    const R = ring.length;
    const TOP = 0;                       // 顶面顶点区间 [0, n*n)
    const BOTRING = n * n;                // 侧壁下缘顶点区间 [BOTRING, BOTRING+R)
    const CENTER = BOTRING + R;           // 底面中心点（扇形三角化用）

    const vCount = CENTER + 1;
    const position = new Float32Array(vCount * 3);
    const uvArr = new Float32Array(vCount * 2);
    const idxArr = [];

    // ---- 写入顶面顶点（已由PlaneGeometry 生成，直接拷贝）----
    for (let i = 0; i < n * n; i++) {
      position[i * 3] = pos.getX(i);
      position[i * 3 + 1] = pos.getY(i);   // 已写入阴刻高度
      position[i * 3 + 2] = pos.getZ(i);
      uvArr[i * 2] = uv.getX(i);
      uvArr[i * 2 + 1] = uv.getY(i);
    }
    // 顶面三角形索引（原样搬移）
    for (let i = 0; i < topGeo.index.count; i++) idxArr.push(topGeo.index.array[i]);

    // ---- 侧壁下缘顶点 ----
    for (let k = 0; k < R; k++) {
      const vi = ring[k];
      const x = pos.getX(vi), z = pos.getZ(vi);
      const b = (BOTRING + k) * 3;
      position[b] = x;
      position[b + 1] = -baseThick;
      position[b + 2] = z;
      const t = k / R;
      uvArr[(BOTRING + k) * 2] = t;
      uvArr[(BOTRING + k) * 2 + 1] = 0;
    }
    // ---- 侧壁三角形：上缘直接引用顶面边界顶点，实现共享 ----
    for (let i = 0; i < R; i++) {
      const j = (i + 1) % R;
      const topA = TOP + ring[i], topB = TOP + ring[j];
      const botA = BOTRING + i, botB = BOTRING + j;
      // 绕序：使法线朝板外侧
      idxArr.push(topA, botA, topB);
      idxArr.push(topB, botA, botB);
    }

    // ---- 底面：直接复用侧壁下缘顶点（不再新建，保证底面与侧壁无缝闭合）----
    // 侧壁下缘环有 4*seg 个点，而底面只需覆盖整块面积。
    // 解法：扇形三角化 —— 每个下缘区间与板心点组成一个三角形，
    // 这样底面与侧壁共用整圈下缘顶点，模型严格闭合。
    const cv = CENTER * 3;
    position[cv] = 0;
    position[cv + 1] = -baseThick;
    position[cv + 2] = 0;
    uvArr[CENTER * 2] = 0.5;
    uvArr[CENTER * 2 + 1] = 0.5;

    // 底面扇形：每个下缘区间→ 一个三角形
    // 绕序：ring 是俯视逆时针方向，故用 (CENTER, i, j) 使法线朝 -Y（朝下）
    for (let i = 0; i < R; i++) {
      const j = (i + 1) % R;
      idxArr.push(CENTER, BOTRING + i, BOTRING + j);
    }

    const merged = new THREE.BufferGeometry();
    merged.setAttribute('position', new THREE.Float32BufferAttribute(position, 3));
    merged.setAttribute('uv', new THREE.Float32BufferAttribute(uvArr, 2));
    merged.setIndex(idxArr);
    merged.computeVertexNormals();

    topGeo.dispose();

    merged.userData = {
      heights, seg, boardW, boardD, reliefDepth, baseThick, margin
    };
    return merged;
  }

  /** 简易 BufferGeometry 合并（只处理 position/uv/index，够本场景用） */
  function mergeGeometries(list) {
    let vCount = 0, iCount = 0;
    list.forEach(g => {
      vCount += g.attributes.position.count;
      iCount += g.index ? g.index.count : g.attributes.position.count;
    });
    const position = new Float32Array(vCount * 3);
    const uv = new Float32Array(vCount * 2);
    const index = new Uint32Array(iCount);
    let vo = 0, io = 0;

    list.forEach(g => {
      const p = g.attributes.position;
      const u = g.attributes.uv;
      position.set(p.array, vo * 3);
      if (u) uv.set(u.array, vo * 2);
      if (g.index) {
        for (let i = 0; i < g.index.count; i++) index[io + i] = g.index.array[i] + vo;
        io += g.index.count;
      } else {
        for (let i = 0; i < p.count; i++) index[io + i] = i + vo;
        io += p.count;
      }
      vo += p.count;
      g.dispose();
    });

    const out = new THREE.BufferGeometry();
    out.setAttribute('position', new THREE.Float32BufferAttribute(position, 3));
    out.setAttribute('uv', new THREE.Float32BufferAttribute(uv, 2));
    out.setIndex(new THREE.BufferAttribute(index, 1));
    out.computeVertexNormals();
    return out;
  }

  /**
   * 用 Canvas 画程序化木纹贴图
   *
   * turned=false（平板刻板用）：年轮条带 + 沿 x 的轻度相位扰动（"人字形"），
   *   像一块刨开的木板。
   * turned=true（**回转体**立体件用，如瓶/灯/香炉/花/塔/圆雕盘）：**去掉一切
   *   沿 u（环向）的明暗**，只留沿 v 的条带。
   *   ★ 为什么必须去掉：立体件的 u 是"绕器身一圈"。贴图里任何随 x 的明暗都会
   *     绕成一圈**竖直的棱** —— 人字形条带的每个 V 尖会变成一条从口到底的竖脊，
   *     整个器身看起来像揉皱的南瓜/水波纹，正是"表面看的好粗糙"。
   *     去掉之后条带在器身上就是一**圈圈同心环**，这才是车木器该有的样子。
   *     （实测对照：把 map 去掉换成纯色，器身完全光顺 —— 波纹 100% 来自贴图，
   *      与几何、法线、UV 都无关；这一步是拿对照图判出来的，不是猜的。）
   *   ★ 但"去掉 x 依赖"之后只剩平滑正弦，糊出来是一片陶土（用户接着反馈
   *     "木质纹理不清晰"）。所以 turned 版的年轮改用**三角形凹口**：
   *       每个周期正中一条窄暗线，两侧线性收到 0（宽度 0.10 / 0.07 个周期）。
   *       正弦在大尺度上只是渐变，窄暗线才有"看得见的年轮"。
   *     再叠加沿 v 的**纤维线**（木射线）：宽度取到 ≈1 个屏幕像素对应的尺度
   *       （2px ≈ 0.2mm），太细会糊成噪声、太粗像划痕。数量刻意压到 ~170 条 ——
   *       500 条以上在 5cm 的周长里会挤成一片均匀加深，反而没有"纹理"。
   *   ★ 另外两件事同样关键（只换贴图是不够的，实测三者缺一不可）：
   *     ① **bumpMap 只给 0.42 倍**（见 _applyMaterial）：车木器的年轮本身就是
   *        一圈圈浅沟，没有这层起伏，纯色差在柔光下会糊成陶土；给到平板那么大
   *        （1.6 倍）又会在曲面上放大成"揉皱的纸"。
   *     ② **各向异性过滤开到硬件上限**：曲面掠射角上的竖纹会被三线性过滤糊掉，
   *        一糊就"不清晰"。这一条最容易漏 —— 光调贴图参数怎么调都差一口气。
   *
   * ⚠️ 两个方向都要**严格可平铺**（周期取整数圈）。立体件用环向 UV：
   *    u=0 与 u=1 是同一条接缝，贴图在 u 上若不连续，器身上就会出现一条
   *    从口到底的竖线（共享顶点下这个接缝消不掉，只能靠贴图本身无缝）。
   *    所以所有三角函数一律写成 `sin(2π·k·x/S)` 这种整数圈形式 ——
   *    原来的 `sin(0.045·x)`（512px 走 3.667 圈）、`cos(0.03·x)`（2.44 圈）
   *    都是不整除的，接缝处相位对不上。纤维短线也要左右各画一次跨界副本。
   *
   * straight=true（**顺纹木雕**用，目前只有「人物」）：与 turned 恰恰**对偶** ——
   *   去掉沿 v 的主成分，只留沿 u 的条带，绕到工件上就是一条条**竖向顺纹**。
   *   ★ 为什么人物必须用它：人物是**多壳体拼合**（头/躯干/两腿/两臂各自一个闭合
   *     实体），而 _uv_figure 的 v 是**全模统一按高度**（为了让颈口处躯干与头的
   *     层线对得上）。用 turned 的纯 v 条带，同一高度上所有零件就是**同一道横
   *     杠**，看过去像"一根木棍上贴了几个零件"，而不是一块木料雕出来的一个人。
   *     改成沿 u 之后，每个零件按**自己的轴心**绕出一圈竖纹，各处方向一致而位置
   *     独立 —— 这才是「一块木头雕的人」。
   *   ★ 随机性（用户明确要求）：顺纹的条带位置**不能用等间距正弦** —— 那会绕成
   *     一圈规整的条纹衫。做法：
   *       ① 条带位置＝**随机间隔**（Σ gap 归一到 1 ⇒ 天然严格可平铺，且疏密不均）；
   *       ② 每条带自己的**宽度/深浅**各自随机（真实木料上没有两条一样的年轮）；
   *       ③ 沿 u 的**低频浓淡包络**（两个随机相位的整数圈正弦相乘）—— 有的段落
   *          密而深、有的段落几乎看不见；
   *       ④ 沿 v 的**轻微摆动**（整数圈）让纤维不是一条条完美直线。
   *     ⚠️ ②③④ 里**一个 v 依赖都不能进"明暗"**（摆动只改相位、不改亮度），否则
   *        又长出横杠 —— 这正是 turned 当年的坑，反过来踩一次。
   */
  function makeWoodTexture(wood, turned, straight) {
    const S = 512;
    const cv = document.createElement('canvas');
    cv.width = cv.height = S;
    const ctx = cv.getContext('2d');

    const base = new THREE.Color(wood.base);
    const grain = new THREE.Color(wood.grain);
    const img = ctx.createImageData(S, S);
    const TAO = Math.PI * 2;
    // 频率先折算成**最接近的整数圈数**（原值 → 圈数）：
    //   x: 0.012→1   0.030→2   0.008→1
    //   y: 0.045→4   0.110→9   0.002→0（本来就只有 0.16 圈，太慢，直接去掉）
    // ⚠️ 取整必须"就近"，不能随手挑大数：x 方向 0.03→8 圈会让 8 圈的横向波
    //    和 9 圈的纵向波干涉成一片菱格交织纹，整个器身看起来像织出来的。
    const K = { x1: 1, x2: 2, x3: 1, y1: 4, y2: 9 };
    // 相位调制幅度（原稿 2.4 / 1.6）。turned 时刻意归零 —— 见函数头。
    const M1 = turned ? 0 : 0.9;
    const M2 = turned ? 0 : 0.6;
    // 三分量权重。turned 时把「随 x 的明暗」这一项整个去掉（W3=0），
    // 剩下的按原比例（0.55:0.28）归一化，免得整体对比度被拉低。
    const W1 = turned ? 0.66 : 0.55;
    const W2 = turned ? 0.34 : 0.28;
    const W3 = turned ? 0.00 : 0.17;
    // turned 专用年轮圈数：主轮 6 + 细轮 17（互质，叠起来不会形成规则网格）。
    // 经 repeat=3 落到器身上是 18 圈 / 51 圈 —— 主轮间距 ≈1.4cm、细轮 ≈0.5cm，
    // 正好是"看得出年轮但不变成条纹衫"的密度。
    const TY1 = 6, TY2 = 17;
    // 年轮剖面＝「三角形凹口」：每个周期正中一条窄暗线，两侧线性收到 0。
    //   · 宽度直接决定观感：太宽变条纹衫，太窄就看不见 ——
    //     实测 0.10 / 0.07 个周期最好（凹口随对照图定的，不是拍脑袋）。
    //   · 幂次 >1 让边缘略陡，像木料上年轮收口的样子。
    //   · 只依赖 y ⇒ 可平铺天然成立（TY1/TY2 都是整数圈）。
    const tri = (d, w) => Math.max(0, 1 - d / w);

    // ---- straight 专用：**随机**的竖向顺纹 ---------------------------------
    // ① 条带位置＝随机间隔。把 Σgap 归一到 1，累积位置自然落在 [0,1) 且首尾相接
    //    ⇒ u 方向**严格可平铺**。这是"随机 + 可平铺"同时成立的关键：
    //    随机间隔只改变"落在哪里"，归一化保证了"总长度正好一圈"。
    // ② 每条带自带宽度（0.0035~0.024 圈 ≈ 1.8~12px）与深度（0.30~0.92）。
    //    宽度用 pow(1.6) 的随机 —— 多数窄、少数宽，像真年轮（窄年轮＝慢生长）。
    const SG = 26;                       // 条数：绕一圈 2 遍贴图 ⇒ 实际 ~52 道
    const sEdge = [];
    {
      const gaps = [];
      let sum = 0;
      for (let i = 0; i < SG; i++) { const g = 0.35 + Math.random() * 1.9; gaps.push(g); sum += g; }
      let acc = 0;
      for (let i = 0; i < SG; i++) {
        acc += gaps[i] / sum;
        sEdge.push({ c: acc - Math.floor(acc),
                     w: 0.0035 + Math.pow(Math.random(), 1.6) * 0.0205,
                     a: 0.30 + Math.random() * 0.62 });
      }
    }
    // ③ 低频浓淡：**只依赖 u**。两个随机相位的整数圈正弦相乘 → "疏—密—疏"的段落感。
    //    范围 0.34~1.20：最淡的段落年轮几乎看不见（真实木料就是这样）。
    const sEnv = (u) => 0.34 + 0.86 * (0.5 + 0.5 * Math.sin(TAO * 1 * u + 2.1))
                                 * (0.62 + 0.38 * (0.5 + 0.5 * Math.sin(TAO * 3 * u + 0.6)));
    // ④ 沿 v 的轻微摆动（**整数圈** ⇒ 可平铺）。只改相位、不改亮度 ——
    //    这是"顺纹不是完美直线"的唯一来源，而亮度仍与 v 无关（不出横杠）。
    const sSway = (v) => 0.0060 * Math.sin(TAO * 2 * v + 1.7)
                       + 0.0030 * Math.sin(TAO * 5 * v + 0.4);

    // ---- 「不规整」的三个自由度 ----------------------------------------
    // 真实车木件上的年轮从来不是等间距的：有的年份长得快（环距宽、色浅），
    // 有的年份长得慢（环距窄、色深），偶尔整段几乎看不出环。所以让
    //   ① 间距：对相位做**低频扰动** warp → "疏—密—疏"的段落感；
    //   ② 线宽：环线本身忽粗忽细；
    //   ③ 浓淡：一条低频包络 env，让某些段落年轮几乎看不见、某些段落很深。
    //
    // ⚠️ 三条都**只依赖 y**（＝ UV 的 v），一个 x 项都不许引。
    //     贴图里只要有随环向（u）的明暗，绕到回转体上就变成一圈竖棱，或者
    //     更糟：被撕成"锯齿虚线"——对照实验里加 u 抖动的那两版就是这么废的。
    // ⚠️ 相位扰动的导数必须**小于**该组年轮的圈数，否则相位不再单调 ⇒ 环线
    //     自己交叉/回折。这里上界 2π·(0.12+0.21+0.245) ≈ 3.6 < TY1 = 6，
    //     环距最多放宽 ≈2.5 倍，全程不交叉。
    // ⚠️ 仍要严格可平铺：三式都是 sin(2π·k·v)（k 为整数）⇒ v=0 与 v=1 同值。
    const warpA = (v) => 0.120 * Math.sin(TAO * 1.0 * v + 0.7)
                       + 0.070 * Math.sin(TAO * 3.0 * v + 2.3)
                       + 0.035 * Math.sin(TAO * 7.0 * v + 1.1);
    const warpB = (v) => 0.120 * Math.sin(TAO * 2.0 * v + 2.1)
                       + 0.060 * Math.sin(TAO * 5.0 * v + 0.3);
    const widA = (v) => 0.10 * (0.58 + 0.80 * (0.5 + 0.5 * Math.sin(TAO * 1.0 * v + 1.3)));
    const widB = (v) => 0.07 * (0.55 + 0.85 * (0.5 + 0.5 * Math.sin(TAO * 2.0 * v + 3.4)));
    const envR = (v) => 0.46 + 0.66 * (0.5 + 0.5 * Math.sin(TAO * 1.0 * v + 0.4))
                             * (0.70 + 0.30 * (0.5 + 0.5 * Math.sin(TAO * 4.0 * v + 2.7)));

    for (let y = 0; y < S; y++) {
      const v = y / S;
      // 每行只算一次（整行同值 —— turned / straight 的"纯单轴依赖"就体现在这里）
      const wA = turned ? warpA(v) : 0;
      const wB = turned ? warpB(v) : 0;
      const gA = turned ? widA(v) : 0.10;
      const gB = turned ? widB(v) : 0.07;
      const eR = turned ? envR(v) : 1;
      const swy = straight ? sSway(v) : 0;     // 只进相位，不进亮度
      for (let x = 0; x < S; x++) {
        let t;
        if (straight) {
          // 竖向顺纹：条带位置由 u 决定（沿 u 走一圈 → 工件上一条条竖纹）。
          // u 加 sway 后可能为负，用 floor 折回 [0,1)（不能用 `%`：负余数会让
          // |u-c| 突然变成 ~1.9，那一段年轮整片消失）。
          const uf = x / S + swy;
          const uu = uf - Math.floor(uf);
          let line = 0;
          for (let i = 0; i < SG; i++) {
            const e = sEdge[i];
            let d = Math.abs(uu - e.c);
            if (d > 0.5) d = 1 - d;          // 环向距离：跨接缝要绕回去（可平铺的关键）
            const l = 1 - d / e.w;
            if (l > 0) line += l * e.a;      // 三角形凹口（与 turned 同一剖面语言）
          }
          // 0.035 的底 + 低频浓淡 → 明暗完全由 u 决定，与 v 无关。
          t = Math.min(1, (0.035 + line * sEnv(uu) * 0.78) * (0.5 + wood.ring));
        } else if (turned) {
          // 纯 v 依赖：不含任何 x 项，绕到器身上就是一圈圈同心环。
          // 相位取 floor 取模（不能用 `%`：warp 可为负，`%` 会给出负余数，
          // |f-0.5| 直接跳到 1.5，那一行整条年轮会凭空消失）。
          const p1 = v * TY1 + wA; const f1 = p1 - Math.floor(p1);
          const p2 = v * TY2 + wB; const f2 = p2 - Math.floor(p2);
          const l1 = Math.pow(tri(Math.abs(f1 - 0.5), gA), 1.1);
          const l2 = Math.pow(tri(Math.abs(f2 - 0.5), gB), 1.1);
          // 0.045 的底让整器不至于是纯亮色；两条年轮按 70:45 叠加（再乘 env）。
          // 最后乘木材预设的强度（胡桃木比竹材深得多），上限截到 1。
          t = Math.min(1, (0.045 + l1 * 0.70 * eR + l2 * 0.45 * eR) * (0.5 + wood.ring));
        } else {
          // 年轮：沿 y 的整数圈正弦 + 沿 x 的整数圈轻微扰动
          const n1 = Math.sin(y / S * TAO * K.y1 + Math.sin(x / S * TAO * K.x1) * M1) * 0.5 + 0.5;
          const n2 = Math.sin(y / S * TAO * K.y2 + Math.cos(x / S * TAO * K.x2) * M2) * 0.5 + 0.5;
          const n3 = Math.sin(x / S * TAO * K.x3) * 0.5 + 0.5;
          t = Math.pow(n1 * W1 + n2 * W2 + n3 * W3, 1.4) * wood.ring;
        }

        const i = (y * S + x) * 4;
        img.data[i]     = Math.round(base.r * 255 * (1 - t) + grain.r * 255 * t);
        img.data[i + 1] = Math.round(base.g * 255 * (1 - t) + grain.g * 255 * t);
        img.data[i + 2] = Math.round(base.b * 255 * (1 - t) + grain.b * 255 * t);
        img.data[i + 3] = 255;
      }
    }
    ctx.putImageData(img, 0, 0);

    // 叠加细纹理丝（木射线 / 木纤维）。
    //   每条都在 3×3 的偏移格上各画一次 —— 跨上/下/左/右边界时自动接续，
    //   保证平铺后看不到断头。
    //   turned：**成簇分布** —— 真实木料的纤维是顺纹成束的，均匀撒点只会在
    //   器身上铺出一张"均匀的网"，看着比年轮还假。
    //     14 个簇（每簇 3~11 条，簇内位置聚拢，长度/粗细/浓淡各自随机）
    //     + 55 条孤立丝，合计 ≈150~200 条，与原 170 条同量级。
    //   ⚠️ 条数别再加：500 条以上在 5cm 的周长里会挤成一片均匀加深，反而没纹理。
    //   横向抖动一律压小（±4.5px），否则绕成竖棱。
    const fiber = (x, y, len, dx, lw, al) => {
      ctx.globalAlpha = al;
      ctx.lineWidth = lw;
      for (const ox of [-S, 0, S]) {
        for (const oy of [-S, 0, S]) {
          ctx.beginPath();
          ctx.moveTo(x + ox, y + oy);
          ctx.lineTo(x + dx + ox, y + len + oy);
          ctx.stroke();
        }
      }
    };
    const vertical = turned || straight;   // 车木与顺纹都是**竖向**纤维，只是"乱度"不同
    ctx.strokeStyle = turned ? '#33200e' : (straight ? '#2e1c0c' : '#3a2410');
    if (vertical) {
      // 顺纹（straight）比车木（turned）更"直"：横向抖动更小、更细长、成束更紧 ——
      //   真实木料的顺纹纤维是一束束笔直的丝；车削件被刀具刮过，反而略乱。
      const fibLen = () => 14 + Math.pow(Math.random(), straight ? 1.7 : 2.2)
                              * (straight ? 300 : 220);   // 长尾：多数短、少数很长
      const cxJit = straight ? 30 : 46;     // 簇内横向散布（px）
      const dxJit = straight ? 3.5 : 9;     // 单根横向抖动（px）—— 必须小，否则绕成斜纹
      const clusters = straight ? 16 : 14;
      for (let ci = 0; ci < clusters; ci++) {
        const cx = Math.random() * S, cy = Math.random() * S;
        const n = 3 + Math.floor(Math.random() * (straight ? 12 : 9));
        for (let i = 0; i < n; i++) {
          fiber(cx + (Math.random() - 0.5) * cxJit, cy + (Math.random() - 0.5) * 120,
                fibLen(), (Math.random() - 0.5) * dxJit,
                Math.random() < 0.45 ? 1 : 2, 0.05 + Math.random() * 0.16);
        }
      }
      for (let i = 0; i < 55; i++) {
        fiber(Math.random() * S, Math.random() * S, fibLen(),
              (Math.random() - 0.5) * dxJit, 1, 0.04 + Math.random() * 0.10);
      }
    } else {
      for (let i = 0; i < 900; i++) {
        fiber(Math.random() * S, Math.random() * S, 6 + Math.random() * 30,
              (Math.random() - 0.5) * 6, 1, 0.08);
      }
    }
    ctx.globalAlpha = 1;

    const tex = new THREE.CanvasTexture(cv);
    tex.wrapS = tex.wrapT = THREE.RepeatWrapping;
    tex.repeat.set(2, 2);
    return tex;
  }

  // ==================== 主控制器 ====================

  const print3d = {
    _scene: null, _renderer: null, _camera: null, _controls: null,
    _mesh: null, _group: null, _raf: null, _ready: false, _visible: false,
    _wood: 'pear', _size: 15, _depth: 2.5, _layers: 3, _tolerance: 2,
    _spin: false, _wire: false, _explode: false, _view: '3d',
    _zoomPct: 100,                // 缩放百分比（100 = 自适应取景）
    _fitDist: 0,                  // 自适应取景对应的相机距离（缩放基准，随视角/视口比例重算）
    _demoSeed: undefined,          // 演示纹样随机种子（每次"换一版"重新随机）
    _isDemo: false,               // 当前是否处于演示模型态（未选真实纹样）
    _spinManual: false,           // 演示态下用户是否已手动干预旋转
    _presets: null,               // 刻刀预设列表
    _presetKey: 'flat',           // 当前刻刀
    _buildSeq: 0,                 // 后端重建请求序号，用于丢弃过期响应
    _history: [],                 // 几何来源历史栈
    _histIdx: -1,                 // 当前历史指针
    _HIST_MAX: 20,                // 历史栈容量
    _heightData: null, _pattern: null, _sourceURL: '',

    // ---------- 工件形态（平板刻板 / 立体工件）----------
    // 立体工件的几何**全部由后端生成**（board_engine 第 7 节），前端只负责
    // 参数收集、GLB 解析与渲染。这里不复制任何造型参数默认值 ——
    // 权威来源是 /api/solid/shapes，否则后端改了造型前端就静默跑旧参数。
    _mode: 'flat',                // 'flat' = 2.5D 阴刻刻板；'solid' = 立体工件
    _shapes: null,                // 造型注册表（后端 /api/solid/shapes 的 shapes）
    _shapeGroups: null,           // 分组清单（同上响应的 groups，有序；null ⇒ 用离线表）
    _shapeMap: null,              // key → 造型规格，便于 O(1) 查默认值与范围
    _outlineLabels: null,         // 轮廓枚举的中文名（后端给，前端不硬编码）
    _pickLabels: null,            // 「按图生成」取主体枚举的中文名（同上，独立一张表）
    _faceLabels: null,            // 人物脸型枚举的中文名（同上，第三张表）
    // ★★ 人物类枚举中文名**总表**（后端 /api/solid/shapes.enumLabels）：
    //   {参数名: {值: 中文名}}，当前覆盖 face/hair/cloth/pants/shoe 五个。
    //   为什么必须走总表而不各开一张字段：新增一个枚举参数要在
    //   「API 返回 / 本实例字段 / _renderShapeParams 三元」各加一处 ⇒ 到第五个
    //   必然漏一处，而漏掉的症状是下拉里显示 long/wide/sneaker **原文**且不报错。
    _enumLabels: null,
    _intKeys: ['petals', 'tiers', 'sides'],
    _qualityCount: 5,             // 精度档位数（后端 SOLID_SEG_BY_QUALITY 长度）
    // ★ 模型二（人偶模型）的默认造型。点「人偶模型」进来看到的就是它，
    //   不是花瓶 —— 用户按「人偶」进来却先看到一只花瓶，是最直接的落差。
    _shape: 'figure',              // 当前造型
    _solid: null,                 // 当前立体参数（key 与后端表单字段同名）
    _solidMeta: null,             // 最近一次立体建模返回的 meta
    _solidGen: 0,                 // 立体建模代次（每次成功替换模型 +1）
    _solidShapesErr: '',          // 造型清单加载失败原因（用于明确提示 + 重试）
    // ★★ 程序化环境贴图的 PMREM 结果（见 init 里的注释）。**必须在实例字段里声明**：
    //   只在 init() 里用 this._envRT = ... 而不在这里声明时，_applyMaterial 读到的是
    //   undefined（走 `|| null` 分支 → envMap = null → anisotropy/clearcoat 又变死参数），
    //   而这种「对象上根本没有这个键」在 JS 里完全静默，正是材质类 bug 最难查的形态。
    _envRT: null,

    /** 初始化渲染器（懒加载，只在首次进入刻板页时创建） */
    init() {
      if (this._ready) return true;
      const canvas = document.getElementById('print3dCanvas');
      if (!canvas) return false;

      const w = canvas.clientWidth || 400;
      const h = canvas.clientHeight || 400;

      let renderer;
      try {
        renderer = new THREE.WebGLRenderer({ canvas, antialias: true, alpha: true, preserveDrawingBuffer: true });
      } catch (e) {
        this.toast('当前浏览器不支持 WebGL，无法显示 3D 预览');
        return false;
      }
      renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
      renderer.setSize(w, h, false);
      renderer.shadowMap.enabled = true;
      renderer.shadowMap.type = THREE.PCFSoftShadowMap;
      renderer.toneMapping = THREE.ACESFilmicToneMapping;
      renderer.toneMappingExposure = 1.05;
      if (THREE.SRGBColorSpace && 'outputColorSpace' in renderer) {
        renderer.outputColorSpace = THREE.SRGBColorSpace;
      }
      this._renderer = renderer;

      const scene = new THREE.Scene();
      this._scene = scene;

      const camera = new THREE.PerspectiveCamera(42, w / h, 0.1, 500);
      camera.position.set(0, 26, 26);
      this._camera = camera;

      const controls = new OrbitControls(camera, canvas);
      controls.enableDamping = true;
      controls.dampingFactor = 0.08;
      controls.minDistance = 8;
      controls.maxDistance = 120;
      controls.maxPolarAngle = Math.PI * 0.49;
      controls.target.set(0, 0, 0);
      controls.autoRotateSpeed = 1.6;
      this._controls = controls;

      // 三点布光 + 环境光，模拟影棚
      scene.add(new THREE.AmbientLight(0xffffff, 0.45));

      const key = new THREE.DirectionalLight(0xfff2df, 1.35);
      key.position.set(16, 28, 18);
      key.castShadow = true;
      key.shadow.mapSize.set(1024, 1024);
      // ★ 阴影必须给 bias / normalBias（默认都是 0），否则会出现**阴影自遮挡
      //   （shadow acne）**：每个面上铺一层细密的菱格网纹，离远了看就是
      //   「表面好粗糙」。它跟贴图无关 —— 把材质换成纯色（map=null）照样在，
      //   关掉 shadowMap 才消失（实测对照图 acne-B / acne-C）。这是「粗糙」
      //   的主因，比 UV/材质更显眼。
      //   阴影正交视锥是 60cm 见方投到 1024²，≈0.59mm 一个纹素；
      //   normalBias 取 0.09cm（≈1.5 纹素）就够压掉，再大接触阴影会脱开物体。
      key.shadow.bias = -0.0006;
      key.shadow.normalBias = 0.09;
      const sc = key.shadow.camera;
      sc.left = -30; sc.right = 30; sc.top = 30; sc.bottom = -30; sc.near = 1; sc.far = 90;
      scene.add(key);

      const fill = new THREE.DirectionalLight(0xdce8ff, 0.5);
      fill.position.set(-18, 12, 10);
      scene.add(fill);

      const rim = new THREE.DirectionalLight(0xffd9a8, 0.45);
      rim.position.set(0, 8, -22);
      scene.add(rim);

      // ★★★ 程序化环境贴图（PMREM）。这是「成品表面不够精美」的**第一修法**，
      //   原因是一条极反直觉的物理事实：
      //     **MeshPhysicalMaterial 的 anisotropy / clearcoat / envMapIntensity
      //       全部只通过「反射环境」起作用，场景里没有 envMap 时它们一律是死参数**
      //       —— anisotropy 写在材质上但没有任何可反射的东西，屏幕上完全不变。
      //   之前只设了 `mat.envMapIntensity = 0.85` 却从没给过 `scene.environment`，
      //   所以那三个参数全是空转（同 anisotropy 那一类死参数，已踩过一次）。
      //   三者各自解决什么：
      //     · envMap    抬暗部（没有环境光时背面是死黑，木纹再细也读不出）
      //     · anisotropy 顺纹丝光（木头被剖开后沿纹理方向拉长的柔光）
      //     · clearcoat  极薄清漆 = 上过一遍木蜡油的手感
      //   ★ 为什么用 PMREMGenerator 而不是随便挂一张图：PBR 的漫反射/镜面 IBL 都要求
      //   **辐照度按 roughness 预滤波**好的 mipmap 链；直接给 Equirectangular 贴图
      //   会被当普通贴图采样，高光炸成一片噪点。PMREM 是 three 内置的正解。
      //   ★ 为什么不用 RoomEnvironment：它是 examples/jsm 里的独立模块，
      //     本项目的 three.module.js 是本地化的单文件（且按约定「除引擎外一切
      //     依赖本地化」），不去为它再引一个文件。用一张 8×4 的程序化渐变
      //     经 PMREM 烘焙，视觉上等价于一只柔光箱灯箱。
      this._envRT = null;
      try {
        const ec = document.createElement('canvas');
        ec.width = 16; ec.height = 8;
        const ectx = ec.getContext('2d');
        const eg = ectx.createLinearGradient(0, 0, 0, 8);
        eg.addColorStop(0.00, '#ffffff');   // 顶部：主柔光箱（最强的方向性来光）
        eg.addColorStop(0.42, '#e8eef6');   // 上半：略偏冷的补光，抬正面
        eg.addColorStop(0.52, '#cdd3dc');   // 地平线：中性灰，避免下半部发脏
        eg.addColorStop(1.00, '#7d6a52');   // 地面：暖褐色弹回，模拟木台反射
        ectx.fillStyle = eg;
        ectx.fillRect(0, 0, 16, 8);
        const etex = new THREE.CanvasTexture(ec);
        etex.mapping = THREE.EquirectangularReflectionMapping;
        etex.colorSpace = THREE.SRGBColorSpace;
        const pm = new THREE.PMREMGenerator(this._renderer);
        pm.compileEquirectangularShader();
        this._envRT = pm.fromEquirectangular(etex);
        scene.environment = this._envRT.texture;
        // scene.environmentIntensity 是 r163+ 的属性；r160 上 envMapIntensity
        // 由材质自己控制，这里不设（多设一个未知属性只会让人误以为它生效了）。
        etex.dispose();
        pm.dispose();
      } catch (e) {
        // 拿不到环境贴图也不能让整个 3D 预览挂掉 —— 退回原来的纯直光布光。
        scene.environment = null;
      }

      const group = new THREE.Group();
      scene.add(group);
      this._group = group;

      // 地面（接收阴影）
      const groundMat = new THREE.ShadowMaterial({ opacity: 0.22 });
      const ground = new THREE.Mesh(new THREE.PlaneGeometry(200, 200), groundMat);
      ground.rotation.x = -Math.PI / 2;
      ground.position.y = -BOARD_THICKNESS - 0.05;
      ground.receiveShadow = true;
      scene.add(ground);

      this._ready = true;
      this._loop();
      return true;
    },

    /** 渲染循环 */
    _loop() {
      const self = this;
      const tick = () => {
        self._raf = requestAnimationFrame(tick);
        if (!self._visible || !self._renderer) return;
        if (self._controls) {
          // 演示态默认自转营造"模型在转"的建模感，但用户点「旋转」可关闭转为手动观察。
          // 真实模型态：跟随用户「旋转」开关。
          const wantSpin = self._isDemo ? !self._spinManual : self._spin;
          if (self._controls.autoRotate !== undefined) self._controls.autoRotate = wantSpin;
          self._controls.update();
        }
        // 滚轮/捏合是 OrbitControls 直接改距离的，这里折算回百分比保持滑杆同步
        self._syncZoomFromCamera();
        self._renderer.render(self._scene, self._camera);
      };
      if (!this._raf) tick();
    },

    /** 进入页面时调用 */
    onShow() {
      this._visible = true;
      if (!this._presets) this.loadPresets();
      // 用户可能在引擎就绪前就切到了「立体工件」 —— 先按当前形态把面板与按钮对齐
      this._syncModeUI();
      if (this._mode === 'solid' && !this._shapes) this.loadSolidShapes();
      this._syncHistoryBtns();
      if (!this._ready) {
        const ok = this.init();
        if (!ok) return;
        this.resize();
        if (this._mode === 'solid') this._rebuildSolid();
        else if (this._heightData) this.rebuild();
        // 未选纹样 → 立刻渲染一个AI 演示刻板，页面一进来就有 3D 建模质感
        else this._buildDemo();
      } else {
        this.resize();
        if (this._mode === 'solid') {
          // 立体件不依赖纹样图，场景就绪即可出一个默认造型
          if (!this._mesh) this._rebuildSolid();
        } else if (!this._heightData && !this._isDemo && !this._mesh) {
          this._buildDemo();
        }
      }
    },

    /**
     * 全屏预览：把预览区铺满视口
     * 不使用原生 Fullscreen API —— 预览区只是页面局部，固定定位方案
     * 更可控（不会连带全屏整个页面、不会丢工具栏），且 Esc 可退出。
     */
    toggleFullscreen() {
      const box = document.getElementById('print3dPreview');
      if (!box) return;
      const on = !box.classList.contains('print3d-fs');

      box.classList.toggle('print3d-fs', on);
      document.body.style.overflow = on ? 'hidden' : '';

      // 同步给所在 section：全屏期间要中和 pageIn 动画残留的 transform
      // （否则 position:fixed 的包含块是 section 而不是视口，全屏框会整体下移），
      // 并把 section 提到站点顶栏之上。
      const holder = document.getElementById('page-print3d');
      if (holder) holder.classList.toggle('print3d-fs-holder', on);

      // 工具栏全屏按钮图标同步
      const btn = document.getElementById('print3dFsBtn');
      if (btn) {
        btn.className = on
          ? 'px-3 py-2 rounded-lg bg-dye text-white transition'
          : 'px-3 py-2 rounded-lg bg-gray-100 text-ink hover:bg-gray-200 transition';
        btn.title = on ? '退出全屏' : '全屏预览';
        const i = btn.firstElementChild;
        if (i) i.className = on ? 'fas fa-compress' : 'fas fa-expand';
      }

      // 画布尺寸变化后需重设渲染尺寸，否则画面拉伸变形
      // 等一帧让布局完成
      requestAnimationFrame(() => {
        this.resize();
        // 全屏前后宽高比完全不同，自适应取景距离必须重算，
        // 但保留用户当前的缩放比例（否则一进全屏就被打回 100%）。
        this._refitZoom(this._zoomPct);
      });

      // 全屏时支持 Esc 退出（监听器只注册一次）
      if (on) {
        if (!this._onEscKey) {
          this._onEscKey = e => {
            if (e.key !== 'Escape') return;
            const b = document.getElementById('print3dPreview');
            if (b && b.classList.contains('print3d-fs')) this.toggleFullscreen();
          };
        }
        document.addEventListener('keydown', this._onEscKey);
      } else if (this._onEscKey) {
        document.removeEventListener('keydown', this._onEscKey);
      }
    },

    onHide() {
      this._visible = false;
      // 离开页面时自动退出全屏，避免状态残留
      const box = document.getElementById('print3dPreview');
      if (box && box.classList.contains('print3d-fs')) this.toggleFullscreen();
    },

    resize() {
      const canvas = document.getElementById('print3dCanvas');
      if (!canvas || !this._renderer) return;
      const w = canvas.clientWidth, h = canvas.clientHeight;
      if (!w || !h) return;
      this._renderer.setSize(w, h, false);
      this._camera.aspect = w / h;
      this._camera.updateProjectionMatrix();
    },

    _setLoading(on, text) {
      const el = document.getElementById('print3dLoading');
      const txt = document.getElementById('print3dLoadingText');
      if (!el) return;
      el.classList.toggle('hidden', !on);
      el.classList.toggle('items-center', on);
      el.classList.toggle('flex', on);
      if (text && txt) txt.textContent = text;
    },

    _showStage(which) {
      const cv = document.getElementById('print3dCanvas');
      const img = document.getElementById('print3dSourceImg');
      const empty = document.getElementById('print3dEmpty');
      const bar = document.getElementById('print3dDemoBar');
      const has = !!this._mesh;
      const demo = !!this._isDemo;

      // 演示态没有原始纹样图，「原图对照」无从谈起 —— 回退到 3D 视图
      const stage = (demo && which === 'src') ? '3d' : which;

      cv.classList.toggle('hidden', !(has && stage !== 'src'));
      img.classList.toggle('hidden', !(has && stage === 'src'));
      empty.classList.toggle('hidden', has);
      if (bar) bar.classList.toggle('hidden', !demo);

      // 缩放条只对 3D 画面有意义：「原图对照」看的是平面图，缩放交给浏览器
      const zoomBar = document.getElementById('print3dZoomBar');
      if (zoomBar) {
        const showBar = has && stage !== 'src';
        zoomBar.classList.toggle('hidden', !showBar);
        zoomBar.classList.toggle('flex', showBar);
      }

      if (has && stage === 'src' && this._sourceURL) img.src = this._sourceURL;
      if (has && stage !== 'src') this.resize();

      ['3d', 'top', 'src'].forEach(v => {
        const b = document.getElementById('print3dTab' + v[0].toUpperCase() + v.slice(1));
        if (!b) return;
        const on = v === stage;
        b.className = 'px-4 py-2 rounded-lg text-sm font-medium transition ' +
          (on ? 'bg-dye text-white' : 'bg-gray-100 text-ink hover:bg-gray-200');
        // 「原图对照」在演示态不可用 → 明确置灰并提示，而非点了没反应
        if (v === 'src' && demo) {
          b.className += ' opacity-45 cursor-not-allowed';
          b.title = '请先选择纹样，即可与原图对照';
        } else if (v !== 'src' || !demo) {
          b.title = '';
        }
      });
    },

    // ---------- 视图切换 ----------

    /**
     * 3D 实体：展示成品（透视相机，斜俯视看整体）
     * 俯视刻纹：用户主刀视角（近垂直俯视 + 掠射光，凸显阴刻凹槽深度）
     *
     * 说明：不切换相机实例，只移动透视相机到正上方并锁定轨道，
     * 这样 OrbitControls 的绑定关系始终有效，无需重建。
     */
    setView(v) {
      // 演示态无原始纹样图，"原图对照" 回退到 3D，避免点了没反应
      const target = (this._isDemo && v === 'src') ? '3d' : v;
      this._view = target;
      this._showStage(target);
      if (!this._camera) return;

      const S = this._size;
      if (target === 'top') {
        // 近乎垂直俯视（留极小偏移避免 up 向量退化）
        this._camera.position.set(0, S * 2.6, 0.001);
        if (this._controls) {
          this._controls.enableRotate = false;   // 锁定为俯视，避免误拖
          this._controls.target.set(0, 0, 0);
          this._controls.autoRotate = false;    // 俯视不转，否则看不清刻纹
          this._controls.update();
        }
        // 掠射光：让凹槽侧壁产生明暗对比，雕刻深度立刻可读
        this._applyRakingLight(true);
      } else if (target === '3d') {
        this._applyRakingLight(false);
        // 演示态用更贴近的斜俯视角度，突出立体感；有真实纹样时拉远看整体
        if (this._isDemo) {
          this._camera.position.set(S * 1.15, S * 1.25, S * 1.55);
        } else {
          this._camera.position.set(0, S * 1.45, S * 1.6);
        }
        if (this._controls) {
          this._controls.enableRotate = true;
          this._controls.target.set(0, 0, 0);
          // 演示态默认自转（除非用户已手动干预）
          this._controls.autoRotate = this._isDemo ? !this._spinManual : this._spin;
          this._controls.update();
        }
      }
      // 原图对照由 _showStage 处理

      // 取景距离按当前视角与视口比例重算，但**保留用户当前的缩放比例** ——
      // 否则每拖一次参数滑杆（会触发重建 → setView）就把用户的缩放打回 100%。
      if (this._mesh && target !== 'src') this._refitZoom(this._zoomPct);
    },

    /** 切换雕刻检视用的掠射光（近乎水平照射，凸显凹槽） */
    _applyRakingLight(on) {
      if (!this._scene) return;
      if (on) {
        if (!this._rakingLight) {
          this._rakingLight = new THREE.DirectionalLight(0xfff6e8, 2.4);
          this._rakingLight.castShadow = false;
        }
        // 位置近乎水平（y 很小），光线掠过板面，凹槽一侧产生阴影
        this._rakingLight.position.set(0.15, this._size * 0.35, this._size * 1.1);
        if (this._scene.children.indexOf(this._rakingLight) === -1) {
          this._scene.add(this._rakingLight);
        }
        this._raking = true;
      } else {
        if (this._rakingLight && this._scene.children.indexOf(this._rakingLight) !== -1) {
          this._scene.remove(this._rakingLight);
        }
        this._raking = false;
      }
    },

    resetCamera() {
      if (!this._camera) return;
      // 「重置视角」= 角度回到 3D 斜俯视 + 缩放回到自适应取景
      this.setView('3d');
      this._refitZoom(100);
    },

    // ---------- 缩放控制 ----------

    /**
     * 反解「自适应取景」对应的相机距离。
     *
     * 投影占比与距离近似成反比，故用比值迭代：量出当前占比 → 按目标占比缩放距离，
     * 迭代三轮即收敛。好处是不必为斜俯视 / 正俯视 / 全屏后的新宽高比各写一套解析式。
     * 副作用：迭代过程中会移动相机，调用方随后必须落到最终位置（见 _refitZoom）。
     *
     * ★★ 归一化的量必须是「**最外角点到画面中心的偏移**」（NDC 直接值），
     *   不是「投影区间半跨度」。两者在对称时相等，但斜俯视下包围盒的**近端角点
     *   离相机更近、投影更靠外**，投影区间因此不对称：
     *   「半跨度达标」≠「四角都在画面内」。
     *   实测（人物立像 18cm 高 × 5.5cm 宽，fov 42）：
     *     距离 24.87 时 NDC y ∈ [−0.771, 1.069] —— 半跨度恰好 0.92 **达标**，
     *     可区间中点是 +0.149（不是 0）⇒ 头顶 maxY>1 **被裁掉 7%**。
     *   高瘦模型跨度大而深度小 ⇒ 不对称量最大，所以是它先暴露。
     *   改判据后同一模型距离变约 28.9，NDC y ∈ [−0.63, 0.84]，完整入画。
     *   ⚠️ 别把 `off` 再除以 2：target(0.92) 的语义是「最外点占画面 92%」，
     *   已经是 NDC 直接值（满幅 1.0），多除一次会等效于放大到溢出。
     */
    _measureFitDistance(target = ZOOM_FIT_SPAN) {
      const cam = this._camera, ctl = this._controls, mesh = this._mesh;
      if (!cam || !ctl || !mesh || !mesh.geometry) return 0;
      const g = mesh.geometry;
      // 分解视图会改写顶点位置，缓存的包围盒可能已过期 → 每次重算（仅在重取景时调用，开销可忽略）
      g.computeBoundingBox();
      const bb = g.boundingBox;
      if (!bb) return 0;

      const V3 = cam.position.constructor;
      const corners = [];
      for (const x of [bb.min.x, bb.max.x])
        for (const y of [bb.min.y, bb.max.y])
          for (const z of [bb.min.z, bb.max.z]) corners.push(new V3(x, y, z));

      mesh.updateMatrixWorld(true);
      const dir = cam.position.clone().sub(ctl.target);
      let dist = dir.length();
      if (!(dist > 0.001)) { dist = this._size * 2; dir.set(0, 1, 1); }
      dir.normalize();

      for (let i = 0; i < 5; i++) {
        cam.position.copy(ctl.target).addScaledVector(dir, dist);
        cam.lookAt(ctl.target);
        cam.updateMatrixWorld();
        let off = 0;
        for (const c of corners) {
          const v = c.clone().applyMatrix4(mesh.matrixWorld).project(cam);
          if (!isFinite(v.x) || !isFinite(v.y)) return dist;
          // NDC 满幅为 1.0（[-1,1] 是画面边缘），off 即「最外点离画面中心多远」
          off = Math.max(off, Math.abs(v.x), Math.abs(v.y));
        }
        if (off <= 0.0001) return dist;
        const k = off / target;
        if (Math.abs(k - 1) < 0.01) break;
        dist *= k;
      }
      return dist;
    },

    /**
     * 把轨道中心对到「模型包围盒中心」。
     *
     * 为什么必须这么做：_measureFitDistance() 只把包围盒投影的**跨度**归一到
     * ZOOM_FIT_SPAN(0.92)，它默认模型围绕取景中心对称。平板刻板的板体大致以原点
     * 为中心，所以一直看不出问题；而立体工件的高度语义是「底座底面在 y=0，造型往上
     * 长」—— 整体全在原点之上。实测花瓶投影 NDC y ∈ [-0.41, 1.41]：跨度确实被调到了
     * 0.92，但整体偏上 0.41，于是**顶部照样被裁掉、底部却空着一大片**，
     * 看上去就像「放大过头」。多层塔同理（NDC y ∈ [-0.28, 1.56]）。
     *
     * 这里只平移取景中心（相机同步平移，视线方向不变），**不动模型本身** ——
     * y=0 必须保留「打印床面」这一物理含义，不能为了取景把工件挪走。
     * 幂等：几何没变时第二次调用算出的位移为 0，直接返回。
     */
    _centerTargetOnMesh() {
      const ctl = this._controls, mesh = this._mesh, cam = this._camera;
      if (!ctl || !mesh || !cam || !mesh.geometry) return false;
      const g = mesh.geometry;
      g.computeBoundingBox();
      const bb = g.boundingBox;
      if (!bb) return false;
      const V3 = cam.position.constructor;
      mesh.updateMatrixWorld(true);
      const c = new V3(
        (bb.min.x + bb.max.x) / 2, (bb.min.y + bb.max.y) / 2, (bb.min.z + bb.max.z) / 2
      ).applyMatrix4(mesh.matrixWorld);
      const dx = c.x - ctl.target.x, dy = c.y - ctl.target.y, dz = c.z - ctl.target.z;
      if (Math.abs(dx) + Math.abs(dy) + Math.abs(dz) < 1e-9) return false;
      ctl.target.set(c.x, c.y, c.z);
      cam.position.set(cam.position.x + dx, cam.position.y + dy, cam.position.z + dz);
      ctl.update();
      return true;
    },

    /** 按基准距离重算缩放区间，并套用缩放百分比 */
    _refitZoom(pct) {
      // 顺序不能反：先对中心，再量跨度。取景中心没对准几何中心时，
      // 「跨度归一」只能把模型调成一半在画面外一半留白（见 _centerTargetOnMesh）。
      this._centerTargetOnMesh();
      const fit = this._measureFitDistance();
      if (!fit) return;
      this._fitDist = fit;
      this._applyZoomLimits();
      this._applyZoomValue(pct === undefined ? this._zoomPct : pct);
    },

    /** min/maxDistance 一律由自适应基准推导 —— 别在别处再写死 `_size * n` */
    _applyZoomLimits() {
      const ctl = this._controls;
      if (!ctl || !this._fitDist) return;
      ctl.minDistance = this._fitDist * (100 / ZOOM_PCT_MAX);
      ctl.maxDistance = this._fitDist * (100 / ZOOM_PCT_MIN);
    },

    /** 把相机沿当前视线推到「指定百分比」对应的距离 */
    _applyZoomValue(pct) {
      const cam = this._camera, ctl = this._controls;
      if (!cam || !ctl || !this._fitDist) return;
      const p = Math.min(ZOOM_PCT_MAX, Math.max(ZOOM_PCT_MIN, Number(pct) || 100));
      this._zoomPct = p;
      const dir = cam.position.clone().sub(ctl.target);
      if (dir.lengthSq() < 1e-6) dir.set(0, 1, 1);
      dir.normalize();
      cam.position.copy(ctl.target).addScaledVector(dir, this._fitDist * (100 / p));
      ctl.update();
      this._syncZoomUI();
    },

    /** 供缩放滑杆调用 */
    applyZoom(pct) { this._applyZoomValue(pct); },

    /** 只恢复自适应取景、保留当前视角角度（工具栏「重置视角」才会连角度一起复位） */
    fitZoom() { this._refitZoom(100); },

    /** ±按钮：越放大步进越大，手感更线性 */
    zoomStep(dir) {
      const step = this._zoomPct >= 150 ? 25 : (this._zoomPct >= 100 ? 20 : 10);
      this._applyZoomValue(this._zoomPct + (dir > 0 ? step : -step));
    },

    _syncZoomUI() {
      const s = document.getElementById('print3dZoom');
      const v = document.getElementById('print3dZoomVal');
      const r = Math.round(this._zoomPct);
      if (s && Math.abs(Number(s.value) - r) > 0.5) s.value = String(r);
      if (v) v.textContent = r + '%';
    },

    /** 滚轮 / 捏合由 OrbitControls 直接改距离，这里把它折算回百分比以保持 UI 同步 */
    _syncZoomFromCamera() {
      const ctl = this._controls, cam = this._camera;
      if (!ctl || !cam || !this._fitDist) return;
      const d = cam.position.distanceTo(ctl.target);
      if (!(d > 0.001)) return;
      const pct = Math.min(ZOOM_PCT_MAX, Math.max(ZOOM_PCT_MIN, this._fitDist * 100 / d));
      if (Math.abs(pct - this._zoomPct) > 0.5) {
        this._zoomPct = pct;
        this._syncZoomUI();
      }
    },

    toggleSpin() {
      this._spin = !this._spin;
      // 演示态下，用户一旦点过「旋转」，就转为手动观察模式（尊重用户意图）
      if (this._isDemo) this._spinManual = true;
      const b = document.getElementById('print3dSpinBtn');
      if (b) b.className = 'py-2 rounded-xl text-sm font-medium transition ' +
        (this._spin ? 'bg-dye text-white' : 'bg-gray-100 text-ink hover:bg-gray-200');
    },

    toggleWireframe() {
      this._wire = !this._wire;
      const b = document.getElementById('print3dWireBtn');
      if (b) b.className = 'py-2 rounded-xl text-sm font-medium transition ' +
        (this._wire ? 'bg-dye text-white' : 'bg-gray-100 text-ink hover:bg-gray-200');
      if (this._mesh) this._applyMaterial();
    },

    toggleExplode() {
      this._explode = !this._explode;
      const b = document.getElementById('print3dExplodeBtn');
      if (b) b.className = 'py-2 rounded-xl text-sm font-medium transition ' +
        (this._explode ? 'bg-dye text-white' : 'bg-gray-100 text-ink hover:bg-gray-200');
      this._applyExplode();
    },

    /** 分解视图：把顶层纹样面抬起来，露出底板 */
    /**
     * 分解视图：抬起纹样层，露出底板。
     *
     * 关键：阴刻模型的顶面高度全部 ≤ 0（凹槽向下），
     * 因此不能用 "y > 0" 判断哪些属于纹样层 ——
     * 那会导致分解视图对阴刻模型完全失效。
     * 正确做法：按到板面基准（y=0）的接近程度判断，
     * 凹槽越浅越接近基准面，越深越属于"被刻掉"的部分。
     */
    _applyExplode() {
      if (!this._mesh) return;
      const g = this._mesh.geometry;
      if (!g || !g.attributes.position) return;

      const ud = g.userData = g.userData || {};
      // 首次进入时记录基准位置（后端模型每次重建都是新几何，故随几何更换）
      if (!ud._basePos || ud._basePosLen !== g.attributes.position.count) {
        ud._basePos = Float32Array.from(g.attributes.position.array);
        ud._basePosLen = g.attributes.position.count;
      }
      const base = ud._basePos;
      const pos = g.attributes.position;

      // 槽深阈值：超过此深度算"已刻掉的部分"，分解时不随之抬起
      const carve = ud.reliefDepth || 0.25;
      const deepCut = carve * 0.55;
      const off = this._explode ? carve * 0.9 + 2.2 : 0;

      for (let i = 0; i < pos.count; i++) {
        const by = base[i * 3 + 1];
        // 未刻区域（贴近板面基准 y=0）随分解抬起；深槽保持原位
        pos.array[i * 3 + 1] = (by > -deepCut) ? by + off : by;
      }
      pos.needsUpdate = true;
      g.computeVertexNormals();
      if (g.boundingBox) g.computeBoundingBox();
      if (g.boundingSphere) g.computeBoundingSphere();
    },

    // ---------- 参数 ----------

    updateParam(key, value) {
      const labels = {
        depth: v => { this._depth = parseFloat(v); const e = document.getElementById('print3dDepthVal'); if (e) e.textContent = this._depth.toFixed(1) + ' mm'; },
        layers: v => { this._layers = parseInt(v, 10); const e = document.getElementById('print3dLayerVal'); if (e) e.textContent = this._layers + ' 层'; },
        // ★ 存的是 **UI 索引**（越大越精细）。发请求前才换算成后端档位。
        tolerance: v => {
          this._tolerance = parseInt(v, 10);
          const e = document.getElementById('print3dTolVal');
          if (e) e.textContent = TOLERANCE_LABEL[this._tolerance] || '标准';
        },
        wood: v => { this._wood = v; },
        size: v => { this._size = parseFloat(v); },
        // 刀头直径 mm（界面显示刀具规格）
        toolRadius: v => {
          this._toolRadius = parseFloat(v);
          const e = document.getElementById('print3dToolVal');
          if (e) e.textContent = 'φ' + this._toolRadius.toFixed(1) + ' mm';
        },
        // 板边倒角 mm
        bevel: v => {
          this._bevel = parseFloat(v);
          const e = document.getElementById('print3dBevelVal');
          if (e) e.textContent = this._bevel.toFixed(1) + ' mm';
        }
      };
      if (!labels[key]) return;
      labels[key](value);

      // 木材只换材质，无需重算几何
      if (key === 'wood') {
        if (this._mesh) this._applyMaterial();
        this.updateSpec();
        return;
      }
      // 尺寸影响整块几何，需重算
      if (key === 'size') {
        this._rebuildCurrent();
        return;
      }
      // 深度/层次/简化度/刀具/倒角：几何参数 → 走后端重算（防抖）
      if (key === 'depth' || key === 'layers' || key === 'tolerance'
        || key === 'toolRadius' || key === 'bevel') {
        this._scheduleRemote();
        this.updateSpec();
        // 防抖结束后再压栈（连续拖动只记录最终状态）
        clearTimeout(this._histTimer);
        this._histTimer = setTimeout(() => this._pushHistory(), 420);
        return;
      }
      this.updateSpec();
    },

    /** 防抖触发后端重建（按当前工件形态分派） */
    _scheduleRemote() {
      if (this._remoteTimer) clearTimeout(this._remoteTimer);
      this._remoteTimer = setTimeout(() => this._rebuildCurrent(), 180);
    },

    /**
     * 用当前纹样图 + 参数请求后端重建刻板
     * 无纹样图（演示态）或无后端时回退本地建模。
     */
    async _rebuildRemote() {
      if (!this._group) return;
      // 演示态没有用户纹样图，调后端无意义
      if (!this._sourceURL || (this._isDemo && !this._pattern)) return;

      // 每次重建领一个序号。换刀/拖滑杆会连续触发多次重建，而后端耗时随参数
      // 波动（未命中缓存时要重采样+建网格），先发的慢请求完全可能后返回。
      // 没有这道闸门，旧响应就会覆盖刚算好的新模型 —— 表现为「换刀后闪回上一把刀」。
      const seq = ++this._buildSeq;

      this._setLoading(true, '正在生成刻板模型…');
      try {
        const img = this._sourceImg || await this._loadImageEl(this._sourceURL);
        this._sourceImg = img;
        const r = await this.requestCarveBoard(img);
        if (seq !== this._buildSeq) return;      // 已被更新的请求取代，丢弃
        const geo = this.parseGLB(r.buffer);
        this._applyCarveGeometry(geo, r.meta);
      } catch (err) {
        if (seq !== this._buildSeq) return;      // 过期请求的报错不该打扰用户
        if (err.unmanufacturable) {
          this.toast('参数超出可制造范围：' + (err.issues[0] || ''));
          return;
        }
        console.warn('[刻板] 后端重建失败，回退本地:', err);
        if (this._heightData && this._heightData.w) this.rebuild();
        else this.toast('模型重建失败，已保留原模型');
      } finally {
        // 只有最新那一次请求有权关掉 loading，否则旧请求先返回会把
        // 仍在进行的新请求的加载态提前抹掉
        if (seq === this._buildSeq) this._setLoading(false);
      }
    },

    _loadImageEl(url) {
      return new Promise((res, rej) => {
        const im = new Image();
        im.crossOrigin = 'anonymous';
        im.onload = () => res(im);
        im.onerror = () => rej(new Error('纹样图加载失败'));
        im.src = url;
      });
    },

    /** 上传图片 → Blob（导出与重建共用） */
    _imgToBlob(img) { return imageToBlob(img); },

    /** 触发下载（导出 STL 用） */
    _downloadBlob(blob, name) { downloadBlob(blob, name); },

    /** 更新右侧工艺参数表（字段名与含义随工件形态切换） */
    updateSpec() {
      const set = (id, v) => { const e = document.getElementById(id); if (e) e.textContent = v; };
      const g = this._mesh && this._mesh.geometry;
      const faces = (g && g.index ? g.index.count / 3
        : g && g.attributes.position ? g.attributes.position.count / 3 : 0);
      set('print3dSpecMesh', faces ? Math.round(faces).toLocaleString() + ' 面' : '—');

      if (this._mode === 'solid') {
        const m = this._solidMeta;
        const s = this._solid || {};
        // 立体件的工期由**体积**决定，与刻板完全不同：刻板按面数算（刀路长度），
        // 立体件按出料量算（约 12 cm³/小时，FDM 0.2mm 层的经验值）。
        set('print3dSpecTime', m && m.volumeCm3
          ? '约 ' + Math.max(1, Math.round(m.volumeCm3 / 12)) + ' 小时（视工艺）' : '—');
        set('print3dSpecSizeL', '成品尺寸');
        set('print3dSpecSize', m && m.baseW
          ? '底 ' + m.baseW.toFixed(1) + ' × ' + m.baseW.toFixed(1)
            + ' × 高 ' + ((m.baseH || 0) + (m.height || 0)).toFixed(1) + ' cm'
          : '—');
        set('print3dSpecThickL', '底座高');
        set('print3dSpecThick', m && m.baseH ? m.baseH.toFixed(1) + ' cm' : '—');
        set('print3dSpecDepthL', '浮雕深度');
        set('print3dSpecDepth', Number(s.relief || 0).toFixed(1) + ' mm');
        set('print3dSpecLayerL', '最小壁厚');
        set('print3dSpecLayer', m && m.minWall ? m.minWall.toFixed(2) + ' cm' : '—');
        set('print3dSpecExtraL', '体积 / 壳体');
        set('print3dSpecExtra', m
          ? m.volumeCm3.toFixed(1) + ' cm³ / ' + (m.shells > 1 ? m.shells + ' 件' : '整体闭合')
          : '—');
        const stat = document.getElementById('print3dMeshStat');
        if (stat && faces) stat.textContent = Math.round(faces).toLocaleString() + ' 三角面';
        return;
      }

      // ---- 平板刻板 ----
      set('print3dSpecTime', faces ? Math.max(3, Math.round(faces / 4200) + 3) + ' 个工作日' : '—');
      set('print3dSpecSizeL', '成品尺寸');
      set('print3dSpecSize', this._size + ' × ' + this._size + ' cm');
      set('print3dSpecThickL', '木板厚度');
      set('print3dSpecThick', BOARD_THICKNESS.toFixed(1) + ' cm');
      set('print3dSpecDepthL', '刻纹深度');
      set('print3dSpecDepth', this._depth.toFixed(1) + ' mm');
      set('print3dSpecLayerL', '刻纹层次');
      set('print3dSpecLayer', this._layers + ' 层');
      const stat2 = document.getElementById('print3dMeshStat');
      if (stat2) stat2.textContent = faces ? Math.round(faces).toLocaleString() + ' 三角面' : '';
    },

    // ==================== 工件形态：平板刻板 / 立体工件 ====================
    //
    // 立体工件的几何**全部由后端生成**（board_engine 第 7 节：正方体底座 + 参数化
    // 三维造型，整体闭合流形）。前端只做三件事：收集参数、解析 GLB、渲染。
    // 因此这里**不设前端本地几何兜底** —— 有意为之：
    //   ① 前端复刻一套回转体/层叠/圆雕盘生成器，两份实现必然漂移；
    //   ② 更需要守住的是「闭合流形、可切片」这个承诺，它只能由后端校验。
    // 后端不可达时如实报错 + 给「重试连接」，而不是悄悄出一份长得像但打不出来的模型。

    /** 切换工件形态（两者共用预览/缩放/全屏/线框/导出，只换几何来源与参数面板） */
    setMode(m) {
      const mode = (m === 'solid') ? 'solid' : 'flat';
      if (this._mode === mode) { this._syncModeUI(); return; }
      this._mode = mode;
      // 分解视图是「刻板面层 / 纹样分层」的概念：立体件上它会把底座顶面整圈抬起、
      // 底座被拉变形（判据是 y≈0，而底座恰好跨在 y=0 上）。切形态时先退出。
      if (this._explode) { this._explode = false; this._applyExplode(); this._syncExplodeBtn(); }
      // 两种形态的参数集完全不同，历史快照互不兼容 —— 切换时清栈，
      // 否则「撤回」会把立体件换成一块平板刻板（形态莫名其妙变了）。
      this._history = [];
      this._histIdx = -1;
      this._syncHistoryBtns();
      this._syncModeUI();
      if (mode === 'solid') {
        if (!this._shapes) this.loadSolidShapes().then(() => this._rebuildCurrent());
        else this._rebuildCurrent();
      } else {
        // 离开立体形态时清掉 meta，避免参数表在重建完成前还显示上一个立体模型的尺寸
        this._solidMeta = null;
        this._rebuildCurrent();
      }
    },

    // ---------- 模型选择（UI 层的二选一，内部仍是 mode + shape 两维） ----------
    //
    // ★ 2026-10-18：原来 UI 是**三选一**（印染刻板 / 立体摆件 / 从图片生成）。
    //   错在哪：后两档本质是**同一件事**——在方形底座上做一个闭合的三维实体，
    //   只是起点不同（挑一个造型 / 传一张图）。并列成两个按钮会让用户先分辨
    //   「工艺差异」再选，而实际上他只想回答「我要平面的还是立体的」。
    //   现在只问这一句：**模型一 平面雕版 / 模型二 人偶模型**。
    //   「按图生成」降级为**人偶模型下的一个造型**（_shape='image'），
    //   它仍在造型下拉里（分组「按图生成」），传图后自动切过去。
    //
    // ⚠️ `_mode` 仍只有 'flat'/'solid'：它有 20+ 处判断，历史快照里存的就是 mode
    //   （_pushHistory/_restoreHistory 按它匹配），扩值会让「撤回」乱跳。

    /**
     * 从 (mode, shape) 反推 UI 上该亮哪张模型卡片。
     * @returns {'board'|'figure'}
     */
    _productOf() {
      return this._mode === 'solid' ? 'figure' : 'board';
    },

    /** 人偶模型的默认造型（点模型二进来时该看到什么） */
    _defaultFigureShape() { return 'figure'; },

    /**
     * 按模型切换（UI 的唯一入口）。
     * @param {'board'|'figure'} p
     */
    setProduct(p) {
      if (p === 'board') { this.setMode('flat'); return; }
      // 兼容旧调用名（历史快照 / 测试脚本里还有 'solid'、'image'）
      if (p === 'solid') p = 'figure';
      if (p === 'image') { this._gotoShape('image'); return; }
      // 已在人偶形态：只是把卡片点亮，不再重建（重建会把用户调好的参数刷掉）
      if (this._mode === 'solid') { this._syncModeUI(); return; }
      // ★ 必须走 _gotoShape 而不是 setMode('solid')：
      //   人偶模型的默认造型是「人物立像」，而 setMode 会拿**当前 _shape** 重建
      //   —— 首次进入时 _shape 还是初始的 'vase'，用户点「人偶模型」却看到一个花瓶。
      this._gotoShape(this._defaultFigureShape());
    },

    /**
     * 「一步到位切到某个立体造型」的公共实现。
     *
     * ⚠️ 为什么不能用 setMode + setShape 简单串起来：
     *   setMode('solid') 在**造型清单还没拿到**时走的是
     *   `loadSolidShapes().then(() => this._rebuildCurrent())` —— 它**不返回 Promise**。
     *   紧接着调 setShape(key) 会因为 `this._shapeMap` 为空而走进「清单尚未就绪」
     *   分支（弹一句 toast 再异步重试），表现出来就是**先出一版 vase、过一会儿才变目标造型**，
     *   中间还闪一次。所以这里必须自己等清单到位，再设造型。
     *
     * ⚠️⚠️ 顺序必须是「**先把 _shape 改成目标，再切模式**」，不能反：
     *   setMode 内那次重建读的是**当时**的 _shape。先 setMode 再改 _shape，
     *   两次重建**并发**跑，先返回的那个用旧 _shape → 画面先闪一下上一个造型。
     *
     * ⚠️ 已在目标形态时 setMode 会提前 return（不再触发重建）⇒ 必须自己补一次。
     *   这三条是同一个 bug 的三个面，抽到这里只此一份实现 ——
     *   复制一份必然漂移（改一边忘了另一边，几周后两个入口表现不一致）。
     */
    /**
     * 「这个造型能不能现在就用」的守卫 —— **单一事实源**。
     *
     * ★ 为什么必须抽出来：切造型的入口有**两个** —— `_gotoShape`（模型卡/一步到位）
     *   与 `setShape`（造型下拉的 change）。两处都写着同一句 image 前置检查时，
     *   只要漏掉一处，症状就是「从某个入口选按图生成没图时不提示」——
     *   而另一个入口照常提示，看起来像随机故障。抽一份，两边共用。
     *
     * 「按图生成」没有图就**没有任何轮廓可挤**，必须前置拦截：
     * 否则用户只看到一个后端 422 toast，而上传入口在面板上方，
     * 他根本不知道要先去补图。给出明确指示 + 把上传按钮高亮出来。
     *
     * @returns {boolean} true = 可以继续
     */
    _canUseShape(key) {
      if (key === 'image' && !this._sourceURL) { this._flashUploadEntry(); return false; }
      return true;
    },

    _gotoShape(key) {
      if (!this._canUseShape(key)) return Promise.resolve(false);

      const applyShape = () => {
        if (!this._shapeMap || !this._shapeMap[key]) {
          this.toast('未找到「' + key + '」造型，请检查后端是否已启动');
          return false;
        }
        this._shape = key;
        this._solid = this._solidDefaults(key);
        const box = document.getElementById('print3dShapeSelect');
        if (box) box.value = key;
        this._renderShapeControls();
        // 换造型 = 新的建模起点，历史栈从零开始（与 setShape 同口径）
        this._history = [];
        this._histIdx = -1;
        this._syncHistoryBtns();
        return true;
      };

      const finish = () => {
        const wasSolid = this._mode === 'solid';
        if (wasSolid) {
          const ok = applyShape();
          if (ok) { this._rebuildCurrent(); this._syncModeUI(); }
          return ok;
        }
        if (!applyShape()) return false;
        this.setMode('solid');   // 内部会用已经改好的 _shape 重建
        return true;
      };

      if (this._shapeMap) return Promise.resolve(finish());
      this.toast('正在获取造型清单…');
      return this.loadSolidShapes().then(finish).catch(() => {
        this.toast('造型清单获取失败，请确认后端已启动');
        return false;
      });
    },

    /** 按当前形态同步面板显隐、按钮态、工艺标签与参数表 */
    _syncModeUI() {
      const solid = this._mode === 'solid';
      // 只有**平板专属**的容器才跟着形态隐藏：
      //   print3dFlatTop   —— 刻刀
      //   print3dFlatPanel —— 刻纹深度 / 层次 / 刀头 / 倒角 / 尺寸 / 简化度
      // ⚠️ 预览舞台（#print3dPreview）与纹样来源（#print3dPattern）是两种形态共用的，
      //    它们的祖先里**不能**出现这里任何一个 id，否则切到立体时舞台会一起消失
      //    （rect 归零、全屏一片空白，且不报错）。
      const flat = document.getElementById('print3dFlatPanel');
      const flatTop = document.getElementById('print3dFlatTop');
      const sp = document.getElementById('print3dSolidPanel');
      if (flat) flat.classList.toggle('hidden', solid);
      if (flatTop) flatTop.classList.toggle('hidden', solid);
      if (sp) sp.classList.toggle('hidden', !solid);

      // ★ 模型是**二**选一（平面雕版 / 人偶模型），高亮哪张卡由 _productOf()
      //   从 (mode, shape) 反推。人偶形态下无论当前是 figure 还是别的造型，
      //   「人偶模型」那张卡都亮 —— 它是同一个模型的两种产物。
      const product = this._productOf();
      const modelCard = (id, on) => {
        const b = document.getElementById(id);
        if (!b) return;
        b.className = 'text-left px-4 py-3 rounded-xl border transition ' + (on
          ? 'border-dye bg-dye/5 shadow-sm'
          : 'border-gray-200 bg-white hover:border-dye/40');
        // 序号徽标与标题随选中态换色（class 整体被覆写，得逐个改）
        const badge = b.firstElementChild && b.firstElementChild.firstElementChild;
        if (badge) {
          badge.className = 'w-5 h-5 rounded-md text-[11px] font-bold flex items-center justify-center '
            + (on ? 'bg-dye text-white' : 'bg-gray-100 text-ink-light');
        }
        const ttl = b.firstElementChild && b.firstElementChild.children[1];
        if (ttl) ttl.className = 'text-sm font-medium ' + (on ? 'text-dye' : 'text-ink');
      };
      modelCard('print3dModelBoard', product === 'board');
      modelCard('print3dModelFigure', product === 'figure');

      const modelNo = document.getElementById('print3dModelNo');
      if (modelNo) modelNo.textContent = product === 'figure' ? '模型二 / 共 2 个' : '模型一 / 共 2 个';

      const hint = document.getElementById('print3dModeHint');
      if (hint) {
        if (product === 'figure') {
          hint.textContent = this._shape === 'image'
            ? '按上传图的明暗主体挤成立体实体（平躺朝上、浮在方形基板上）；没图时下方会明确提示'
            : '方形底座 + 真三维人偶造型，整体闭合可直接 3D 打印 / 数控加工；'
              + '纹样可刻在底座侧面与造型表面，造型下拉里还有「按图生成」可用一张图直接起形';
        } else {
          hint.textContent = '平板上阴刻纹样，得到可直接上机雕刻的刻板（2.5D 浮雕）';
        }
      }
      const tag = document.getElementById('print3dProcessTag');
      if (tag) tag.textContent = solid ? '3D 打印 / 数控加工' : '数控雕刻';
      // 右栏标题与左栏预览标题也跟着换，否则「人偶模型」配着「刻板工艺 / 纹样刻板预览」
      const setTxt = (id, v) => { const e = document.getElementById(id); if (e) e.textContent = v; };
      setTxt('print3dProcessTitle', solid ? '人偶制作工艺' : '刻板工艺');
      setTxt('print3dPreviewTitle', solid ? '人偶模型预览' : '纹样刻板预览');
      setTxt('print3dSpecTitle', solid ? '当前模型参数' : '当前工艺参数');
      setTxt('print3dMakeNote', solid
        ? '下单后按体积计价出料，3D 打印约 1~3 天、数控精雕 3~5 个工作日。实木件可反复上蜡保养，'
          + '日常避免暴晒与骤干；表面刀刻棱角属正常工艺表现。'
        : '下单后3-5个工作日制作完成，默认顺丰快递。刻板可反复蘸蜡使用数百次，建议每50次后补蜡养护。');

      // 纹样来源是共用的控件，但两种形态下它的去向不同：
      // 平板 → 纹样高度场阴刻；立体 → 底座侧面 / 造型表面浮雕（或作圆雕盘剪影轮廓）。
      // 标题跟着改口径，用户在立体形态下才知道这个下拉框是干什么用的。
      const pl = document.getElementById('print3dPatternLabel');
      if (pl) {
        pl.textContent = solid
          ? '纹样来源（刻在底座侧面 / 造型表面；浮雕开关见下方参数）'
          : '纹样来源';
      }

      // 右栏三张说明卡同样要跟着换口径 —— 否则界面明明在「人偶模型」，
      // 卡片还在讲「纹样图转高度场后CNC阴刻」，前后自相矛盾。
      const card = (id, v) => { const e = document.getElementById(id); if (e) e.textContent = v; };
      if (solid) {
        card('print3dCardAT', '一体圆雕');
        card('print3dCardAD', '人物立像与器物造型一次生成：方形实木底座 + 真三维躯体，五官、盘扣、衣纹浮雕皆为几何雕出，整体闭合流形、无开放边');
        card('print3dCardBT', '纹样上身');
        card('print3dCardBD', '传统版样可刻在底座四个侧面与造型表面，阳刻凸起、阴刻凹陷；也可用「按图生成」把一张图的明暗直接挤成立体实体');
        card('print3dCardCT', '两种工艺');
        card('print3dCardCD', '3D 打印（FDM/光固化）或数控精雕均可；最小壁厚 1mm 起，悬垂面较大时会提示加支撑。人物立像建议按实心出件以免头部悬空');
      } else {
        card('print3dCardAT', '精准数控');
        card('print3dCardAD', '纹样图转高度场后CNC阴刻，最细刀路0.1mm；凹槽不上蜡即染靛蓝，凸起留白花');
        card('print3dCardBT', '优质硬木');
        card('print3dCardBD', '梨木/樱桃木/胡桃木多层叠合，纹理细腻、耐水耐温，浸蜡不翘不裂');
        card('print3dCardCT', '手工精修');
        card('print3dCardCD', '每一块刻板经老师傅手工打磨、上蜡保养，边缘光滑不伤布面');
      }

      // 「分层」只对印染刻板有意义 —— 立体件上判据（y≈0）会把底座顶面整圈抬起、
      // 把底座拉变形（见 _applyExplode 的注释）。
      // ★ 立体形态下**整格不出现**，而不是置灰占位：置灰的按钮在一排里看着能点，
      //   用户会反复试。「看细节」这一行在立体件上就只有旋转与线框两格。
      const ex = document.getElementById('print3dExplodeBtn');
      if (ex) {
        ex.hidden = solid;
        ex.disabled = solid;
        ex.title = '分层视图：抬起纹样层，露出底板';
        ex.classList.remove('opacity-40', 'cursor-not-allowed');
      }
      // 隐藏第三格后让剩下两格平分整行，否则它们只占 2/3 宽、右侧空一块
      const viewRow = document.getElementById('print3dViewRow');
      if (viewRow) {
        viewRow.classList.toggle('grid-cols-2', solid);
        viewRow.classList.toggle('grid-cols-3', !solid);
      }
      const extraRow = document.getElementById('print3dSpecExtraRow');
      if (extraRow) extraRow.classList.toggle('hidden', !solid);
      this.updateSpec();
    },

    _syncExplodeBtn() {
      const b = document.getElementById('print3dExplodeBtn');
      if (!b) return;
      const solid = this._mode === 'solid';
      b.className = 'py-2 rounded-xl text-sm font-medium transition ' +
        (this._explode ? 'bg-dye text-white' : 'bg-gray-100 text-ink hover:bg-gray-200') +
        (solid ? ' opacity-40 cursor-not-allowed' : '');
    },

    /**
     * 拉取后端造型注册表（名称/说明/默认值/取值范围/中文标签）。
     * 后端不可达时用**离线兜底清单**渲染界面，让用户能看到可选项与参数控件，
     * 并给出明确原因 + 「重试连接」—— 而不是留一片空白。
     */
    async loadSolidShapes() {
      const box = document.getElementById('print3dShapeSelect');
      let data = null;
      try {
        await resolveApi(true);
        const r = await fetch(api('/api/solid/shapes'));
        if (!r.ok) throw await httpError(r);
        data = await readJson(r);
        if (!data || data.__error || !data.shapes || !data.shapes.length) {
          throw new Error('造型清单为空');
        }
      } catch (e) {
        this._solidShapesErr = (e && e.message) || String(e);
        console.warn('[立体工件] 造型清单接口不可用：', this._solidShapesErr);
        data = null;
      }

      if (data) {
        this._solidShapesErr = '';
        this._shapes = data.shapes;
        this._outlineLabels = data.outlineLabels || FALLBACK_OUTLINE_LABELS;
        this._pickLabels = data.pickLabels || FALLBACK_PICK_LABELS;
        this._faceLabels = data.faceLabels || FALLBACK_FACE_LABELS;
        // ★ 总表优先；没有就退回离线的 face 表（别让 hair/pants/shoe 出英文）
        this._enumLabels = (data.enumLabels && typeof data.enumLabels === 'object')
          ? data.enumLabels : { face: FALLBACK_FACE_LABELS };
        // 分组清单：**后端是唯一事实源**（含顺序）。后端没给就退回离线表，
        // 但绝不置空 —— 置空会让 _renderShapeOptions 把所有造型塞进「其他」。
        this._shapeGroups = (Array.isArray(data.groups) && data.groups.length)
          ? data.groups : FALLBACK_SHAPE_GROUPS;
        if (Array.isArray(data.intKeys) && data.intKeys.length) this._intKeys = data.intKeys;
        if (data.limits && data.limits.qualityCount) this._qualityCount = data.limits.qualityCount;
      } else {
        this._shapes = FALLBACK_SHAPES;
        this._outlineLabels = FALLBACK_OUTLINE_LABELS;
        this._pickLabels = FALLBACK_PICK_LABELS;
        this._faceLabels = FALLBACK_FACE_LABELS;
        this._enumLabels = { face: FALLBACK_FACE_LABELS };
        this._shapeGroups = FALLBACK_SHAPE_GROUPS;
      }
      this._shapeMap = {};
      this._shapes.forEach(s => { this._shapeMap[s.key] = s; });
      if (!this._shapeMap[this._shape]) this._shape = this._shapes[0].key;
      // 换清单（后端可用 → 兜底 / 兜底 → 后端）后，参数按新造型的默认值重来，
      // 避免带着旧清单里的字段继续提交。
      this._solid = this._solidDefaults(this._shape);

      if (box) {
        box.disabled = false;
        box.innerHTML = '';
        this._renderShapeOptions(box);
      }
      this._showSolidNotice(this._solidShapesErr
        ? ('造型清单没取到：' + this._solidShapesErr.slice(0, 70)
          + ' —— 请确认后端已启动（start_server.bat），再点「重试连接」')
        : '', !!this._solidShapesErr);
      this._renderShapeControls();
    },

    /**
     * 把造型清单渲染成分组下拉（<optgroup>）。
     *
     * ★ 为什么必须分组：16 个造型平铺一长条，用户要滚动才找得到，
     *   而且看不出「哪些是能用的器皿、哪些是纯观赏」——
     *   造型名本身（花瓶/塔/圆雕盘/牌位）之间没有任何线索。
     *
     * ★ 为什么按 group 而不是 family 分：见 FALLBACK_SHAPE_GROUPS 上方那段
     *   —— family 是几何生成器（11 个 lathe），按它分组等于没分。
     *
     * ★ 用 createElement + new Option 而不是拼 innerHTML 字符串：
     *   option 的 text 一旦含尖括号就会把 HTML 解析坏（造型名是后端给的，
     *   将来加带符号的名字就会静默吞掉后面的选项）；new Option 走文本节点，
     *   天然免疫，也不用手动转义。
     */
    _renderShapeOptions(box) {
      if (!box) return;
      box.innerHTML = '';
      const shapes = this._shapes || [];
      const groups = (this._shapeGroups && this._shapeGroups.length)
          ? this._shapeGroups : FALLBACK_SHAPE_GROUPS;
      const placed = new Set();
      // 按 groups 的声明顺序建组 —— 顺序本身就是信息（最常用在前）
      groups.forEach(g => {
        const members = shapes.filter(s => s.group === g.key);
        if (!members.length) return;          // 空组不渲染，否则下拉里一行灰字
        placed.add(g.key);
        const og = document.createElement('optgroup');
        og.label = g.label || g.key;
        members.forEach(s => {
          const opt = new Option(s.name, s.key);
          og.appendChild(opt);
        });
        box.appendChild(og);
      });
      // ★ 兜底：任何没被上面认领的造型（后端新增了组但前端兜底表里没有）
      //   全部丢进「其他」—— 绝不能因为前端没跟上就让造型从下拉里消失。
      //   这个错不报任何异常：下拉照样渲染得出来，只是少了几项。
      const orphan = shapes.filter(s => !placed.has(s.group));
      if (orphan.length) {
        const og = document.createElement('optgroup');
        og.label = '其他';
        orphan.forEach(s => og.appendChild(new Option(s.name, s.key)));
        box.appendChild(og);
        console.warn('[立体工件] 有造型未归入已声明分组，已放进「其他」：',
          orphan.map(s => s.key).join(', '));
      }
      box.value = this._shape;
    },

    /** 某分组的中文名（后端没给就查离线表，都没有就返回键本身） */
    _groupLabelOf(key) {
      const g = ((this._shapeGroups && this._shapeGroups.length)
        ? this._shapeGroups : FALLBACK_SHAPE_GROUPS).find(x => x.key === key);
      return (g && g.label) || key || '';
    },

    /** 「重试连接」：重新拉造型清单并立即重建模型 */
    retrySolid() {
      this._solidShapesErr = '';
      this.loadSolidShapes().then(() => this._rebuildCurrent());
    },

    _showSolidNotice(msg, show) {
      const el = document.getElementById('print3dSolidNotice');
      const tx = document.getElementById('print3dSolidNoticeText');
      if (!el) return;
      if (tx) tx.textContent = msg || '';
      el.classList.toggle('hidden', !show);
    },

    /**
     * 某个枚举参数的**中文名表**（值 → 名）。
     * 唯一事实源优先级：后端 enumLabels 总表 → 旧的三张独立表 → 空。
     * ★ 必须写成一个函数而不是把 a || b ? c : d 塞进表达式 ——
     *   `&&` 的优先级高于 `?:`，混写会解析成 (a||b)?c:d，取到错的那张表，
     *   症状是「下拉里显示英文原文」且不报错。
     */
    _enumLabelTable(k) {
      const t = this._enumLabels && this._enumLabels[k];
      if (t && Object.keys(t).length) return t;
      if (k === 'pick') return this._pickLabels || FALLBACK_PICK_LABELS;
      if (k === 'face') return this._enumLabels && this._enumLabels.face
        ? this._enumLabels.face
        : (this._faceLabels || FALLBACK_FACE_LABELS);
      return this._outlineLabels || {};
    },

    /** 当前造型的参数默认值（取自注册表，不在前端硬编码任何数值） */
    _solidDefaults(key) {
      const spec = (this._shapeMap || {})[key] || (this._shapes || [])[0] || {};
      const d = Object.assign({}, spec.defaults || {});
      d.shape = key;
      d.quality = 2;
      d.baseW = 0;          // 0 = 按造型外径自动
      d.baseH = 1.2;
      d.relief = 1.6;       // 界面单位 mm，提交时换算成 cm
      d.patternOn = 'both';
      return d;
    },

    /** 按注册表自动渲染造型参数控件 —— 后端新增造型，前端一行都不用改 */
    _renderShapeControls() {
      const box = document.getElementById('print3dShapeParams');
      const spec = (this._shapeMap || {})[this._shape];
      if (!box || !spec) return;
      const ints = this._intKeys || [];
      const q = this._solid || this._solidDefaults(this._shape);
      const rows = [];
      Object.keys(spec.defaults || {}).forEach(k => {
        const label = (spec.labels || {})[k] || k;
        const def = spec.defaults[k];
        const rg = (spec.ranges || {})[k];
        if (typeof def === 'string') {
          // 字符串参数 = 枚举。中文名表**按参数名**选，优先级：
          //   ① enumLabels[k]（后端总表，face/hair/cloth/pants/shoe）
          //   ② 旧的三张独立表（pick / face / outline）
          // ⚠️ 取值列表优先读 spec.ranges[k]；读不到才退回中文名表的键。
          //    两者混用会把「圆雕盘的 5 种轮廓」列进「取主体」的下拉里。
          const lab = this._enumLabelTable(k);
          const opts = (rg && rg.length) ? rg : Object.keys(lab || {});
          rows.push(`<div>
            <label class="text-xs text-ink-light mb-1 block">${label}</label>
            <select onchange="print3d.updateSolidParam('${k}',this.value)"
              class="w-full px-3 py-2 rounded-lg border border-gray-200 text-sm bg-white">
              ${opts.map(o => `<option value="${o}"${o === q[k] ? ' selected' : ''}>${lab[o] || o}</option>`).join('')}
            </select></div>`);
          return;
        }
        const isInt = ints.indexOf(k) !== -1 || Number.isInteger(def);
        const lo = rg ? rg[0] : (isInt ? 1 : 0.1);
        const hi = rg ? rg[1] : def;
        const step = isInt ? 1 : ((hi - lo) > 8 ? 0.5 : 0.05);
        const shown = (q[k] === undefined) ? def : q[k];
        rows.push(`<div>
          <div class="flex justify-between text-xs text-ink-light mb-1">
            <span>${label}</span><span id="print3dSp_${k}" class="font-mono">${shown}</span>
          </div>
          <input type="range" id="print3dS_${k}" min="${lo}" max="${hi}" step="${step}" value="${shown}"
            oninput="print3d.updateSolidParam('${k}',this.value)" class="w-full accent-dye cursor-pointer">
        </div>`);
      });
      box.innerHTML = rows.join('');
      const desc = document.getElementById('print3dShapeDesc');
      if (desc) desc.textContent = spec.desc || '';
      const fam = document.getElementById('print3dShapeFamily');
      if (fam) {
        // ★ 这里显示的是**品类**（器皿/陈设/礼器/人物/按图生成），
        //   不是几何生成器（回转体/层叠楼阁/圆雕盘…）。
        //   两点原因：
        //   ① 品类对用户有意义（下拉已按它分组，这里是选中项的归属提示）；
        //      「回转体」是工程术语，用户读不出「这是什么」。
        //   ② 原来那张 { lathe: '回转体', ... } 的硬编码表**后端加造型就得同步加一行**，
        //      忘了不报错、只是标签空白。现改成读后端给的 group（唯一事实源），
        //      新增造型前端零改动。
        //   保留 element id 不变（print3dShapeFamily）纯粹是为了不碰 HTML；
        //   语义上它现在装的是 group，不是 family。
        fam.textContent = this._groupLabelOf(spec.group);
      }
      this._syncSolidLabels();
    },

    /**
     * 高亮「上传纹样图」入口 2.4 秒。
     *
     * 为什么要有这个：产品类型选「从图片生成」时若没图，后端会返回 422
     * （「按图生成」必须先上传图片）。只弹 toast 的话，用户不知道要去哪上传；
     * 而上传按钮只是参数区里的一个次要控件，不提示就等于没有。
     */
    _flashUploadEntry() {
      const hint = '请先选一张图片：在下方「上传纹样图」点一下，选择 PNG/JPG 后即可生成';
      const btn = document.querySelector('#print3Pattern button, #print3dPattern button');
      const up = document.getElementById('print3dUpload');
      if (btn) {
        btn.classList.add('border-dye', 'bg-dye/10');
        btn.setAttribute('title', hint);
        setTimeout(() => {
          btn.classList.remove('border-dye', 'bg-dye/10');
          btn.removeAttribute('title');
        }, 2400);
      }
      if (up) up.setAttribute('aria-label', hint);
      this.toast(hint, 4200);
    },

    /** 切换造型：参数回到该造型的默认值，然后重建 */
    setShape(key) {
      if (!this._shapeMap || !this._shapeMap[key]) {
        // 清单还没拿到 —— 不要静默忽略，提示并补拉一次
        this.toast('造型清单尚未就绪，正在重新获取…');
        this.loadSolidShapes().then(() => { if (this._shapeMap && this._shapeMap[key]) this.setShape(key); });
        return;
      }
      // ★★ 「按图生成」降级成人偶模型下的一个造型后，前置拦截必须走 _canUseShape
      //   （守卫本体在那边，这里只留调用）—— 入口有两个，守卫只能有一份。
      if (!this._canUseShape(key)) return;
      if (this._shape === key) return;
      this._shape = key;
      this._solid = this._solidDefaults(key);
      const box = document.getElementById('print3dShapeSelect');
      if (box) box.value = key;
      this._renderShapeControls();
      // ★ 换造型后必须重刷整栏说明：模型二下「按图生成」与其他人偶造型的
      //   提示语口径不同（一个讲「从上传图挤实体」，一个讲「底座+三维造型」）。
      //   漏了这一句，用户选完造型看到的还是上一个造型的说明。
      this._syncModeUI();
      // 换造型 = 新的建模起点（与换纹样同一口径），历史栈从零开始
      this._history = [];
      this._histIdx = -1;
      this._syncHistoryBtns();
      this._rebuildCurrent();
    },

    updateSolidParam(key, value) {
      if (!this._solid) this._solid = this._solidDefaults(this._shape);
      const isInt = key === 'quality' || (this._intKeys || []).indexOf(key) !== -1;
      this._solid[key] = isInt ? parseInt(value, 10) : parseFloat(value);
      this._syncSolidLabels(key);
      this.updateSpec();
      this._scheduleSolid();
      clearTimeout(this._histTimer);
      this._histTimer = setTimeout(() => this._pushHistory(), 420);
    },

    /** 把立体参数的当前值回填到界面（含底座/浮雕/精度几个全局控件） */
    _syncSolidLabels(key) {
      const set = (id, v) => { const e = document.getElementById(id); if (e) e.textContent = v; };
      const s = this._solid || {};
      if (key) set('print3dSp_' + key, s[key]);
      set('print3dBaseHVal', Number(s.baseH || 0).toFixed(1) + ' cm');
      set('print3dBaseWVal', (!s.baseW ? '自动' : Number(s.baseW).toFixed(1) + ' cm'));
      set('print3dReliefVal', (Number(s.relief || 0)).toFixed(1) + ' mm');
      set('print3dQualityVal', QUALITY_LABEL[Math.min(Number(s.quality) || 0, QUALITY_LABEL.length - 1)] || '标准');
      const bind = (id, v) => { const e = document.getElementById(id); if (e && v != null) e.value = v; };
      bind('print3dBaseH', s.baseH);
      bind('print3dBaseW', s.baseW);
      bind('print3dRelief', s.relief);
      bind('print3dQuality', s.quality);
      const po = document.getElementById('print3dPatternOn');
      if (po && s.patternOn != null) po.value = s.patternOn;
    },

    _scheduleSolid() {
      if (this._solidTimer) clearTimeout(this._solidTimer);
      this._solidTimer = setTimeout(() => this._rebuildSolid(), 200);
    },

    /** 统一的重建入口：按当前形态分派到立体 / 后端刻板 / 前端本地刻板 */
    _rebuildCurrent() {
      if (this._mode === 'solid') { this._rebuildSolid(); return; }
      if (this._sourceURL && !this._isDemo) { this._rebuildRemote(); return; }
      if (this._heightData && this._heightData.w) { this.rebuild(); return; }
      // ★ 兜底：既无纹样图也无高度场（如从人偶模型切回平板的演示态），
      //   此前两个条件都不命中 → 函数静默返回，场景里残留上一个立体模型，
      //   表现为「切回平面雕版后 3D 视口还停在人偶」。这里显式重建演示刻板。
      this._isDemo = true;
      this._buildDemo();
    },

    /** 立体参数 → FormData（字段名与后端表单一致） */
    _solidFormData(image) {
      const spec = (this._shapeMap || {})[this._shape] || {};
      const s = this._solid || {};
      const fd = new FormData();
      fd.append('shape', this._shape);
      // 只提交「当前造型声明的参数」+ 全局参数。若把上一个造型的残值（比如给塔送 belly）
      // 一起发过去，后端会把它当成有效输入 —— 出来的模型和界面控件对不上。
      Object.keys(spec.defaults || {}).forEach(k => {
        if (s[k] !== undefined && s[k] !== null) fd.append(k, String(s[k]));
      });
      fd.append('quality', String(s.quality != null ? s.quality : 2));
      fd.append('baseW', String(s.baseW || 0));
      fd.append('baseH', String(s.baseH != null ? s.baseH : 1.2));
      fd.append('relief', String(Number(s.relief || 0) * RELIEF_MM_TO_CM));
      fd.append('patternOn', String(s.patternOn || 'both'));
      if (image) fd.append('image', image, 'pattern.png');
      return fd;
    },

    /** 调用后端立体工件接口 → { buffer: GLB, meta } */
    async requestSolid(imageEl) {
      const blob = !imageEl ? null
        : (imageEl instanceof Blob) ? imageEl : await imageToBlob(imageEl);
      await resolveApi();
      const r = await fetch(api('/api/solid/build'),
        { method: 'POST', body: this._solidFormData(blob) });
      if (r.status === 422) {
        const err = await readJson(r);
        const e = new Error((err && (err.error || err.__error)) || 'unmanufacturable');
        e.issues = (err && err.issues) || [];
        e.unmanufacturable = true;
        throw e;
      }
      if (!r.ok) throw await httpError(r);
      const buf = await r.arrayBuffer();
      // ★ 这些头必须同时在 board_engine.EXPOSE_HEADERS 与 server.py 的
      //   CORS(expose_headers=…) 里列名，否则跨源（页面 5500 / 后端 5000）全部读到 null。
      const n = (h) => Number(r.headers.get(h)) || 0;
      const meta = {
        shape: r.headers.get('X-Shape') || this._shape,
        buildMs: n('X-Build-Ms'), faceCount: n('X-Face-Count'), vertCount: n('X-Vert-Count'),
        closed: r.headers.get('X-Closed') === '1',
        cached: r.headers.get('X-Cache') === 'hit',
        baseW: n('X-Base-W'), baseH: n('X-Base-H'), height: n('X-Height'),
        minWall: n('X-Min-Wall'), overhangRatio: n('X-Overhang'),
        volumeCm3: n('X-Volume'), shells: n('X-Shells'),
        needsSupport: r.headers.get('X-Needs-Support') === '1'
      };
      return { buffer: buf, meta };
    },

    /** 立体建模：参数（+可选纹样图）→ 后端 → GLB */
    async _rebuildSolid() {
      if (this._mode !== 'solid') return;
      if (!this._group && !this.init()) return;
      if (!this._shapes) { await this.loadSolidShapes(); if (!this._shapes) return; }

      // 与刻板共用同一个序号闸门（_buildSeq）：连续拖滑杆会发多次请求，
      // 先发的慢请求完全可能后返回，没有这道闸门就会出现「模型闪回上一组参数」。
      const seq = ++this._buildSeq;
      this._setLoading(true, '正在生成立体模型…');
      try {
        // 「按图生成」没有图就**没有任何轮廓可挤**，后端会明确拒绝。
      // 前端必须先在这里拦一次：否则用户刚切到这个造型、还没上传图，
      // 就先看到一个 422 的报错 toast，而面板上根本没有任何「请先上传图」的提示。
        const needImg = this._shape === 'image';
        if (needImg && !this._sourceURL) {
          this._setLoading(false);
          this._showSolidNotice(
            '「按图生成」需要先上传一张图片：点上方「上传纹样图」选择图片，'
            + '系统会提取它的主体轮廓并按明暗挤出实体。', true);
          return;
        }
        const wantImg = !!(this._solid && this._solid.patternOn !== 'none') || needImg;
        let img = null;
        if (wantImg && this._sourceURL) {
          img = this._sourceImg || await this._loadImageEl(this._sourceURL);
          this._sourceImg = img;
        }
        const r = await this.requestSolid(img);
        if (seq !== this._buildSeq) return;
        this._applySolidGeometry(this.parseGLB(r.buffer), r.meta);
        this._pushHistory();
      } catch (err) {
        if (seq !== this._buildSeq) return;         // 过期请求的报错不该打扰用户
        if (err.unmanufacturable) {
          this.toast('参数超出可制造范围：' + (((err.issues || [])[0]) || ''), 5200);
          return;
        }
        console.warn('[立体工件] 建模失败：', err);
        this._showSolidNotice('立体工件需要后端支持：' + ((err && err.message) || err)
          + ' —— 请确认后端已启动（start_server.bat），再点「重试连接」', true);
        this.toast('立体建模失败：' + String((err && err.message) || err).slice(0, 60), 6000);
      } finally {
        if (seq === this._buildSeq) this._setLoading(false);
      }
    },

    /** 用后端返回的立体几何替换场景中的模型 */
    _applySolidGeometry(geo, meta) {
      if (!this._group) return;
      if (this._mesh) {
        this._group.remove(this._mesh);
        this._mesh.geometry.dispose();
        if (this._mesh.material) this._mesh.material.dispose();
        this._mesh = null;
      }
      if (this._base && this._base !== this._mesh) {
        this._group.remove(this._base);
        this._base.geometry.dispose();
        if (this._base.material) this._base.material.dispose();
      }
      this._solidMeta = meta || null;
      // 建模代次：每次成功替换立体模型就 +1。
      // 用途不只是排障 —— 验证脚本必须靠它判断「这一次重建真的完成了」：
      // 面数不能当信号（花瓶/灯笼/香炉/立体花在同一精度下分段数相同、面数一模一样），
      // 光看面数「没变化」会把一次成功的重建误判成没反应。
      this._solidGen = (this._solidGen || 0) + 1;

      this._mesh = new THREE.Mesh(geo, null);
      this._mesh.castShadow = true;
      this._mesh.receiveShadow = true;
      this._applyMaterial();
      this._group.add(this._mesh);
      this._base = this._mesh;

      if (this._explode) { this._explode = false; this._syncExplodeBtn(); }
      this._isDemo = false;
      this._spinManual = false;
      this._applyZoomLimits();
      this.setView(this._view || '3d');
      this.updateSpec();

      const stat = document.getElementById('print3dMeshStat');
      if (stat && meta) {
        const ms = meta.buildMs ? (meta.cached ? '缓存命中' : meta.buildMs + 'ms') : '';
        stat.textContent = (meta.faceCount || 0).toLocaleString() + ' 三角面'
          + (ms ? ' · ' + ms : '') + (meta.closed ? '' : ' · 未闭合');
      }

      // 制造提示：悬垂 / 未闭合 / 底座被自动放大 —— 全部如实报出，不静默降质。
      // 「底座被自动放大」由请求值与响应头对比得出，不必为此再加一个中文字符的响应头
      // （HTTP 头是 latin-1，塞中文会直接编码失败）。
      const tip = document.getElementById('print3dPrintTip');
      if (tip) {
        const sp = tip.querySelector('span');
        const msgs = [];
        if (!this._sourceURL && this._solid && this._solid.patternOn !== 'none') {
          msgs.push('未选纹样，当前为素面（选纹样后即可刻上图案）');
        }
        const req = Number((this._solid || {}).baseW) || 0;
        if (meta && req > 0 && meta.baseW > req + 1e-6) {
          msgs.push('底座边长已由 ' + req.toFixed(1) + ' 自动放大到 '
            + meta.baseW.toFixed(1) + ' cm（容纳造型外径）');
        }
        if (meta && meta.needsSupport) {
          msgs.push('悬垂面 ' + Math.round((meta.overhangRatio || 0) * 100)
            + '%，3D 打印建议加支撑');
        }
        if (meta && !meta.closed) msgs.push('几何未完全闭合，请勿直接送加工');
        if (msgs.length) {
          if (sp) sp.textContent = msgs.join('；');
          tip.classList.remove('hidden');
        } else {
          tip.classList.add('hidden');
        }
      }
      this._showSolidNotice('', false);
    },

    /** 导出立体 STL（后端负责 cm→mm 与闭合性校验，前端只下载） */
    async _exportSolidSTL() {
      try {
        let blob = null;
        if (this._sourceURL && this._sourceImg && this._solid && this._solid.patternOn !== 'none') {
          blob = await imageToBlob(this._sourceImg);
        }
        await resolveApi();
        const r = await fetch(api('/api/solid/stl'),
          { method: 'POST', body: this._solidFormData(blob) });
        if (r.status === 422) {
          const err = await readJson(r);
          this.toast('参数超出可制造范围：' + (((err && err.issues) || [])[0] || ''));
          return;
        }
        if (!r.ok) throw await httpError(r);
        const buf = await r.arrayBuffer();
        const nm = ((this._shapeMap || {})[this._shape] || {}).name || this._shape;
        this._downloadBlob(new Blob([buf], { type: 'model/stl' }),
          this._safeName() + '_' + nm + '.stl');
        const closed = r.headers.get('X-Closed') === '1';
        this.toast(closed ? 'STL 已导出（闭合流形，可直接打印 / 加工）'
          : 'STL 已导出（几何未完全闭合，请勿直接送加工）', 4600);
      } catch (err) {
        console.error(err);
        this.toast('导出失败：' + String((err && err.message) || err).slice(0, 60), 5200);
      }
    },

    // ---------- 刻刀预设 ----------

    /**
     * 拉取后端刻刀预设列表并渲染成按钮组
     * 后端不可用时用本地兜底列表，保证功能可用
     */
    async loadPresets() {
      let list = null;
      try {
        await resolveApi();                       // 静态伺服时必须先定位后端
        const r = await fetch(api('/api/carve/presets'));
        if (r.ok) {
          const j = await readJson(r);
          if (j && !j.__error) list = j.presets;
        }
      } catch (e) {
        console.warn('[刻板] 预设接口不可用，使用内置列表:', (e && e.message) || e);
      }
      if (!list || !list.length) {
        list = [
          { key: 'flat', name: '平口刀', detailHint: '通用', desc: '' },
          { key: 'round', name: '圆口刀', detailHint: '花卉', desc: '' },
          { key: 'vee', name: '三角刀', detailHint: '几何', desc: '' },
          { key: 'chisel', name: '錾刀', detailHint: '细密', desc: '' },
        ];
      }
      this._presets = list;
      this._renderPresets();
    },

    _renderPresets() {
      const row = document.getElementById('print3dPresetRow');
      if (!row || !this._presets) return;
      row.innerHTML = this._presets.map(p => {
        const on = (this._presetKey || 'flat') === p.key;
        return `<button onclick="print3d.applyPreset('${p.key}')" title="${(p.desc || '').replace(/"/g, '&quot;')}"
          class="px-2.5 py-1.5 rounded-lg text-xs font-medium transition ${on ? 'bg-dye text-white' : 'bg-gray-100 text-ink hover:bg-gray-200'}">
          ${p.name}</button>`;
      }).join('');
      const cur = this._presets.find(p => p.key === (this._presetKey || 'flat'));
      const hint = document.getElementById('print3dPresetHint');
      if (hint && cur) hint.textContent = cur.detailHint || '';
    },

    /** 换一把刻刀重刻（保留纹样与用户当前参数，只改刀法特性） */
    applyPreset(key) {
      if (this._presetKey === key) return;
      this._presetKey = key;
      this._renderPresets();
      if (this._mode === 'solid') { this._rebuildCurrent(); return; }
      if (this._sourceURL && !this._isDemo) {
        this._rebuildRemote();
        // 建模完成后再压栈，确保快照与实际渲染的模型一致
        clearTimeout(this._histTimer);
        this._histTimer = setTimeout(() => this._pushHistory(), 320);
      } else {
        this.toast('请先选择纹样，再换刻刀重刻');
      }
    },

    // ---------- 撤销 / 重做 ----------
    // 记录"几何来源"而非参数：换刀/换纹样/改参数都会产生一条记录，
    // 撤回时重新用历史参数请求后端重建（比缓存几何轻量，且跨会话可靠）

    /** 压入一条历史（记录"几何来源"而非几何本身，撤回时按参数重建） */
    _pushHistory() {
      // 立体工件：快照是「造型 + 全部立体参数」，与刻板的参数集完全不同
      if (this._mode === 'solid') {
        if (!this._solid) return;
        const ss = { mode: 'solid', shape: this._shape, solid: Object.assign({}, this._solid) };
        const curS = this._history[this._histIdx];
        if (curS && JSON.stringify(curS) === JSON.stringify(ss)) return;
        this._history = this._history.slice(0, this._histIdx + 1);
        this._history.push(ss);
        if (this._history.length > this._HIST_MAX) {
          this._history.splice(0, this._history.length - this._HIST_MAX);
        }
        this._histIdx = this._history.length - 1;
        this._syncHistoryBtns();
        return;
      }
      if (!this._sourceURL || this._isDemo) return;
      const snap = {
        mode: 'flat',
        depth: this._depth,
        layers: this._layers,
        tolerance: this._tolerance,      // UI 索引（越大越精细）；还原时同口径
        wood: this._wood,
        size: this._size,
        toolRadius: this._toolRadius,
        bevel: this._bevel,
        presetKey: this._presetKey || 'flat'
      };
      const cur = this._history[this._histIdx];
      if (cur && JSON.stringify(cur) === JSON.stringify(snap)) return;  // 状态未变不记录
      // 截断 redo 分支
      this._history = this._history.slice(0, this._histIdx + 1);
      this._history.push(snap);
      // 深度 0.3 触发新提交（此时_histIdx 指向最后一帧）
      if (this._history.length > this._HIST_MAX) {
        this._history.splice(0, this._history.length - this._HIST_MAX);
      }
      this._histIdx = this._history.length - 1;
      this._syncHistoryBtns();
    },

    _syncHistoryBtns() {
      const u = document.getElementById('print3dUndoBtn');
      const r = document.getElementById('print3dRedoBtn');
      if (u) u.disabled = this._histIdx <= 0;
      if (r) r.disabled = this._histIdx >= this._history.length - 1;
    },

    undo() {
      if (this._histIdx <= 0) { this.toast('没有可撤回的操作'); return; }
      this._histIdx--;
      this._restoreHistory();
    },

    redo() {
      if (this._histIdx >= this._history.length - 1) { this.toast('没有可重做的操作'); return; }
      this._histIdx++;
      this._restoreHistory();
    },

    async _restoreHistory() {
      const s = this._history[this._histIdx];
      if (!s) return;
      this._syncHistoryBtns();
      // 兜底：快照记录的是哪种形态，就切回那种形态再还原
      // （正常路径 setMode/setShape 已清栈，这里防的是残留的旧快照）
      if (s.mode && s.mode !== this._mode) { this._mode = s.mode; this._syncModeUI(); }

      // 立体工件快照：还原造型与全部立体参数后重建
      if (s.mode === 'solid') {
        this._shape = s.shape;
        this._solid = Object.assign({}, s.solid);
        const box = document.getElementById('print3dShapeSelect');
        if (box) box.value = this._shape;
        this._renderShapeControls();
        this._rebuildSolid();
        this.toast(this._histIdx === 0 ? '已撤回至初始状态' : '已撤回');
        return;
      }

      this._depth = s.depth; this._layers = s.layers;
      this._tolerance = s.tolerance; this._wood = s.wood;
      this._size = s.size; this._toolRadius = s.toolRadius;
      this._bevel = s.bevel; this._presetKey = s.presetKey;
      this._syncParamLabels();
      this._renderPresets();
      if (this._sourceURL) {
        this._rebuildRemote();
        this.toast(this._histIdx === 0 ? '已撤回至初始状态' : '已撤回');
      }
    },

    /** 把当前参数回填到界面控件（撤回后调用） */
    _syncParamLabels() {
      const set = (id, v) => { const e = document.getElementById(id); if (e) e.textContent = v; };
      set('print3dDepthVal', this._depth.toFixed(1) + ' mm');
      set('print3dLayerVal', this._layers + ' 层');
      set('print3dTolVal', (TOLERANCE_LABEL && TOLERANCE_LABEL[this._tolerance]) || '标准');
      set('print3dToolVal', 'φ' + (this._toolRadius != null ? this._toolRadius.toFixed(1) : '0.8') + ' mm');
      set('print3dBevelVal', (this._bevel != null ? this._bevel.toFixed(1) : '1.2') + ' mm');
      // 同步 range 控件位置
      const bind = (id, v) => { const e = document.getElementById(id); if (e && v != null) e.value = v; };
      bind('print3dDepth', this._depth);
      bind('print3dLayer', this._layers);
      bind('print3dTool', this._toolRadius != null ? this._toolRadius : 0.8);
      bind('print3dBevel', this._bevel != null ? this._bevel : 1.2);
    },

    // ---------- 纹样加载 ----------

    /**
     * 调用后端刻板接口：上传纹样图+ 参数 → 返回 glTF 二进制
     * 后端完成重采样/建网格/导出，主线程只负责解析与渲染。
     * 后端不可用时（如纯静态部署）自动回退到前端本地建模。
     */
    async requestCarveBoard(imageEl, opts) {
      // 复用 imageToBlob（按 UPLOAD_MAX_SIDE 归一）而不是就地建全尺寸 canvas。
      // 曾直接用 imageEl.naturalWidth 建 canvas，把 3466×3466 原图整体编码上传，
      // 而后端 image_to_height(max_side=1024) 第一件事就是缩到 1024 —— 白白多编码
      // 28 倍的字节、多传约 5MB，也让「建模」与「导出 STL」（走 420 的 _imgToBlob）
      // 两条路径喂给后端的分辨率长期不一致。
      const blob = (imageEl instanceof Blob)
        ? imageEl
        : await imageToBlob(imageEl);

      const fd = new FormData();
      fd.append('image', blob, 'pattern.png');
      // ★ UI 索引 → 后端档位：后端 from_tolerance 是「越大越简」，
      //   UI 是「越大越精细」，两者互为反函数（5 档翻转）。
      fd.append('tolerance', String(TOLERANCE_FLIP[this._tolerance] ?? 2));
      fd.append('depth', String(this._depth));
      fd.append('layers', String(this._layers));
      fd.append('boardW', String(this._size));
      fd.append('boardD', String(this._size));
      fd.append('toolRadius', String(this._toolRadius != null ? this._toolRadius : 0.8));
      fd.append('bevel', String(this._bevel != null ? this._bevel : 1.2));
      fd.append('presetKey', String(this._presetKey || 'flat'));

      await resolveApi();
      const r = await fetch(api('/api/carve/board'), { method: 'POST', body: fd });
      if (r.status === 422) {
        // 制造可行性校验不通过 —— 明确告知原因，不静默产出坏模型
        const err = await readJson(r);
        const e = new Error((err && (err.error || err.__error)) || 'unmanufacturable');
        e.issues = (err && err.issues) || [];
        e.unmanufacturable = true;
        throw e;
      }
      if (!r.ok) throw await httpError(r);
      const buf = await r.arrayBuffer();
      // ★ 这些头必须同时在 board_engine.EXPOSE_HEADERS 与 server.py 的
      //   CORS(expose_headers=…) 里列名，否则跨源访问时全部读到 null。
      const meta = {
        buildMs: Number(r.headers.get('X-Build-Ms')) || 0,
        faceCount: Number(r.headers.get('X-Face-Count')) || 0,
        vertCount: Number(r.headers.get('X-Vert-Count')) || 0,
        closed: r.headers.get('X-Closed') === '1',
        cached: r.headers.get('X-Cache') === 'hit',
        // 下面两个后端一直在发、前端却长期漏读：
        //   maxCarve     → _applyCarveGeometry 里的 userData.reliefDepth（分解视图的深槽阈值）
        //   needsSupport → 打印提示「槽壁较陡，3D 打印需加支撑」
        // 漏读的后果是 reliefDepth 恒为兜底 0.25、支撑提示永不出现。
        maxCarve: Number(r.headers.get('X-Max-Carve')) || 0,
        maxTiltDeg: Number(r.headers.get('X-Max-Tilt')) || 0,
        remainingWall: Number(r.headers.get('X-Remaining-Wall')) || 0,
        needsSupport: r.headers.get('X-Needs-Support') === '1'
      };
      return { buffer: buf, meta: meta };
    },

    /**
     * 解析 GLB → BufferGeometry
     * 只支持本项目导出的最小结构（POSITION/NORMAL/TEXCOORD_0 + uint32 索引），
     * 无需引入完整 glTF Loader（省一个网络请求与解析开销）。
     */
    parseGLB(buffer) {
      const dv = new DataView(buffer);
      if (dv.getUint32(0, true) !== 0x46546C67) throw new Error('非法 GLB 魔数');
      const total = dv.getUint32(8, true);
      if (total > buffer.byteLength) throw new Error('GLB 长度异常');

      const td = new TextDecoder();
      let off = 12, json = null, bin = null, binStart = 0;
      while (off < total) {
        const clen = dv.getUint32(off, true);
        const ctype = dv.getUint32(off + 4, true);
        const body = new Uint8Array(buffer, off + 8, clen);
        if (ctype === 0x4E4F534A) json = JSON.parse(td.decode(body));   // 'JSON'
        else if (ctype === 0x004E4942) { bin = body; binStart = off + 8; }  // 'BIN\0'
        off += 8 + clen + ((4 - (clen % 4)) % 4);                       // 4 字节对齐
      }
      if (!json || !bin) throw new Error('GLB 缺少 JSON 或 BIN 块');

      const prim = json.meshes[0].primitives[0];
      const read = (accIdx) => {
        const acc = json.accessors[accIdx];
        const bv = json.bufferViews[acc.bufferView];
        const comps = { 5126: 4, 5125: 4, 5123: 2 }[acc.componentType];
        const nComp = { VEC3: 3, VEC2: 2, SCALAR: 1 }[acc.type];
        const stride = bv.byteStride || nComp * comps;   // 规范允许交错缓冲
        // ★ bufferView.byteOffset 是相对 **buffer（即 BIN 块本体）** 的，不是相对文件。
        //   这里必须加上 BIN 块在文件中的起始偏移 binStart，否则整表前移 binStart 字节：
        //     · binStart 是 12 的整数倍时 → 顶点整体「错位」若干条（数组平移）；
        //     · 不是 12 的倍数时 → 连 4 字节对齐都保不住，全是噪声。
        //   实测（vase q2: binStart=996=12×83）：前 83 个顶点读出 13595.1 之类的垃圾，
        //   包围盒被撑到 1e37 → 自适应取景距离跟着算成 1e37 → 相机飞到 1e37 之外，
        //   预览区一片空白，而且**不报任何异常**，只有几何量能看出来。
        const base = binStart + (bv.byteOffset || 0) + (acc.byteOffset || 0);
        const Ctor = acc.componentType === 5125 ? Uint32Array
          : acc.componentType === 5123 ? Uint16Array : Float32Array;
        const out = new Ctor(acc.count * nComp);
        for (let i = 0; i < acc.count; i++) {
          const src = base + i * stride;
          for (let k = 0; k < nComp; k++) {
            const p = src + k * comps;
            out[i * nComp + k] = acc.componentType === 5126 ? dv.getFloat32(p, true)
              : acc.componentType === 5125 ? dv.getUint32(p, true)
                : dv.getUint16(p, true);
          }
        }
        return out;
      };

      const geo = new THREE.BufferGeometry();
      geo.setAttribute('position', new THREE.BufferAttribute(read(prim.attributes.POSITION), 3));
      if (prim.attributes.NORMAL != null) {
        geo.setAttribute('normal', new THREE.BufferAttribute(read(prim.attributes.NORMAL), 3));
      }
      if (prim.attributes.TEXCOORD_0 != null) {
        geo.setAttribute('uv', new THREE.BufferAttribute(read(prim.attributes.TEXCOORD_0), 2));
      }
      if (prim.indices != null) geo.setIndex(new THREE.BufferAttribute(read(prim.indices), 1));
      geo.computeBoundingBox();
      geo.computeBoundingSphere();

      // 兜底自检（读错字节的「照妖镜」）：顶点读到垃圾时，几何**依然**面数正常、
      // 闭合检查也能过 —— 只是把相机骗到几亿单位之外，屏幕空白而控制台干净。
      // 所以宁可在这里明确报错，让调用方走降级/提示，也不要静默给用户一块空白预览。
      // 阈值 1e4 cm 远超本项目任何造型（最大塔高 30 cm），不会误伤正常模型。
      const bb = geo.boundingBox;
      const c = [bb.min.x, bb.min.y, bb.min.z, bb.max.x, bb.max.y, bb.max.z];
      const ext = Math.max(bb.max.x - bb.min.x, bb.max.y - bb.min.y, bb.max.z - bb.min.z);
      if (!c.every(Number.isFinite) || !Number.isFinite(ext) || ext > 1e4) {
        throw new Error('GLB 顶点数据异常（包围盒 ' + ext.toExponential(2)
          + '），已阻止渲染以免显示空白模型');
      }
      return geo;
    },

    /** 用后端返回的 glTF 替换场景中的刻板模型 */
    _applyCarveGeometry(geo, meta) {
      if (!this._group) return;
      // 释放旧模型（贴图由 _baseTex 持有，此处不动，避免误释放当前材质正在用的贴图）
      if (this._mesh) {
        this._group.remove(this._mesh);
        this._mesh.geometry.dispose();
        if (this._mesh.material) this._mesh.material.dispose();
      }
      if (this._base && this._base !== this._mesh) {
        this._group.remove(this._base);
        this._base.geometry.dispose();
        if (this._base.material) this._base.material.dispose();
      }

      // 让分解视图与线框等依赖 userData 的功能在后端模型上同样可用
      geo.userData = geo.userData || {};
      geo.userData.reliefDepth = (meta && meta.maxCarve) || 0.25;

      // 材质由 _applyMaterial 统一创建并按木材缓存贴图
      this._mesh = new THREE.Mesh(geo, null);
      this._mesh.castShadow = true;
      this._mesh.receiveShadow = true;
      this._applyMaterial();
      this._group.add(this._mesh);
      this._base = this._mesh;

      // 若用户处于分解视图，新几何需按当前状态重新展开
      if (this._explode) this._applyExplode();

      this._isDemo = false;
      this._spinManual = false;
      // 缩放区间由自适应基准推导（见 _applyZoomLimits），不要在这里写死尺寸倍数
      this._applyZoomLimits();
      this.setView(this._view || '3d');
      this.updateSpec();
      // 标题栏展示面数、构建耗时与加工可行性
      const stat = document.getElementById('print3dMeshStat');
      if (stat && meta) {
        const ms = meta.buildMs ? (meta.cached ? '缓存命中' : meta.buildMs + 'ms') : '';
        stat.textContent = (meta.faceCount || 0).toLocaleString() + ' 三角面'
          + (ms ? ' · ' + ms : '');
        // 超陡壁占比高时提示需支撑（FDM 打印常识）
        const tip = document.getElementById('print3dPrintTip');
        if (tip) {
          if (meta.needsSupport) {
            tip.textContent = '槽壁较陡，3D 打印需加支撑';
            tip.classList.remove('hidden');
          } else {
            tip.classList.add('hidden');
          }
        }
      }
    },

    loadPatternById(id) {
      const p = (typeof patternData !== 'undefined' ? patternData : []).find(x => x.id === id);
      if (!p) return;
      this._pattern = p;
      const img = new Image();
      // 项目真实纹样图路径规则
      const candidates = [
        `./pattern-img/${encodeURIComponent(p.ethnicity || '')}/${p.id}.jpg`,
        `./pattern-img/${p.id}.jpg`
      ];
      let idx = 0;
      img.onload = async () => {
        // ---- 立体工件：纹样只作为「刻在造型/底座上的图案」，几何由后端生成 ----
        if (this._mode === 'solid') {
          this._sourceURL = img.src;
          this._sourceImg = img;
          this._heightData = {};
          this._history = [];       // 新纹样 = 新的历史起点
          this._histIdx = -1;
          this._rebuildSolid();     // 成功后由 _rebuildSolid 压入首个快照
          return;
        }
        this._setLoading(true, '正在解析纹样轮廓…');
        try {
          const r = await this.requestCarveBoard(img);
          const geo = this.parseGLB(r.buffer);
          this._sourceURL = img.src;
          this._heightData = {};   // 标记"已有模型"，避免 clearMesh 重建演示态
          this._applyCarveGeometry(geo, r.meta);
          // 新纹样 =新的历史起点
          this._history = [];
          this._histIdx = -1;
          this._pushHistory();
        } catch (err) {
          if (err.unmanufacturable) {
            this.toast('参数超出可制造范围：' + (err.issues[0] || ''));
            return;   // 保留上一个可用模型，不覆盖
          }
          console.warn('[刻板] 后端不可用，回退前端建模:', err);
          // 回退：前端本地建模，保证离线/静态部署仍可用
          try {
            const cv = imageToCanvas(img);
            const hf = buildHeightField(cv);
            hf.data = blur(hf.data, hf.w, hf.h, 2);
            this._heightData = hf;
            this._sourceURL = img.src;
            this.rebuild();
          } catch (err2) {
            console.error(err2);
            this.toast('纹样解析失败，请更换纹样或上传自定义图片');
          }
        } finally {
          this._setLoading(false);
        }
      };
      img.onerror = () => {
        if (idx < candidates.length - 1) { img.src = candidates[++idx]; return; }
        // 立体工件不依赖纹样图：无实拍图也能出素面模型（如实告知，而不是空白）
        if (this._mode === 'solid') {
          this._sourceURL = '';
          this._sourceImg = null;
          this.toast('该纹样暂无实拍图，已按素面生成立体工件');
          this._rebuildSolid();
          return;
        }
        this._heightData = null;
        this.clearMesh();
        this._sourceURL = '';
        this.toast('该纹样暂无实拍图，请上传自定义纹样图生成模型');
      };
      img.src = candidates[0];
    },

    /** 上传自定义纹样图（刻板：作纹样高度场；立体工件：作造型表面 / 底座浮雕，
     *  以及圆雕盘「剪影图」轮廓） */
    loadFromFile(file) {
      if (!file || !/^image\//.test(file.type)) {
        this.toast('请选择图片文件（PNG / JPG）');
        return;
      }
      this._setLoading(true, '正在生成刻板模型…');
      const reader = new FileReader();
      reader.onload = async e => {
        const img = new Image();
        img.onload = async () => {
          this._sourceImg = img;
          this._sourceURL = e.target.result;
          this._pattern = { name: file.name, ethnicity: '自定义' };
          if (this._mode === 'solid') {
            this._heightData = {};
            this._history = [];
            this._histIdx = -1;
            this._setLoading(false);
            this._rebuildSolid();
            return;
          }
          try {
            // 优先走后端刻板建模
            const r = await this.requestCarveBoard(img);
            const geo = this.parseGLB(r.buffer);
            this._heightData = {};
            this._applyCarveGeometry(geo, r.meta);
            // 新纹样 = 新的历史起点
            this._history = [];
            this._histIdx = -1;
            this._pushHistory();
            this.toast('自定义纹样模型已生成');
          } catch (err) {
            console.warn('[刻板] 后端不可用，回退前端建模:', err);
            try {
              const cv = imageToCanvas(img);
              const hf = buildHeightField(cv);
              hf.data = blur(hf.data, hf.w, hf.h, 2);
              this._heightData = hf;
              this.rebuild();
              this.toast('自定义纹样模型已生成');
            } catch (err2) {
              console.error(err2);
              this.toast('图片解析失败，请换一张试试');
            }
          } finally {
            this._setLoading(false);
          }
        };
        img.onerror = () => { this._setLoading(false); this.toast('图片无法读取'); };
        img.src = e.target.result;
      };
      reader.onerror = () => { this._setLoading(false); this.toast('文件读取失败'); };
      reader.readAsDataURL(file);
    },

    clear() {
      this._heightData = null;
      this._pattern = null;
      this._sourceURL = '';
      this._sourceImg = null;
      // 换纹样即重置历史与撤销栈
      this._history = [];
      this._histIdx = -1;
      this._syncHistoryBtns();
      this.clearMesh();
      this.updateSpec();
    },

    clearMesh() {
      if (!this._group) return;
      if (this._mesh) {
        this._group.remove(this._mesh);
        this._mesh.geometry.dispose();
        if (this._mesh.material) this._mesh.material.dispose();
        this._mesh = null;
      }
      // 一体模型下 _base 与 _mesh 是同一对象，仅在指向不同 Mesh 时才需单独清理
      if (this._base && this._base !== this._mesh) {
        this._group.remove(this._base);
        this._base.geometry.dispose();
        if (this._base.material) this._base.material.dispose();
      }
      this._base = null;
      // 贴图由 _baseTex 统一持有并按木材缓存，此处一并释放并清空标记，
      // 避免 material.map.dispose() 与 _baseTex 指向同一对象造成重复释放
      if (this._baseTex) {
        this._baseTex.dispose();
        this._baseTex = null;
        this._texKey = null;
      }
      // 未选纹样时展示演示刻板，保持 3D 建模的真实质感；
      // 立体形态下改为重建一个默认造型（演示用的「平板刻板」在立体形态里是错的形态）
      if (this._mode === 'solid') this._rebuildSolid();
      else if (!this._heightData) this._buildDemo();
      else this._showStage(this._view);
    },

    /**
     * 演示刻板：未选择纹样时展示
     * 用 Canvas 画一幅程序化豆染团花（靛底白花），喂给同一条位移管线，
     * 得到与真实模型完全一致的木纹浮雕实体，而非静态占位图。
     */
    _buildDemo() {
      if (!this._group) return;
      const hf = this._demoHeightField(this._demoSeed);
      if (!hf) return;

      const geo = buildReliefGeometry(hf.data, hf.w, hf.h, {
        segments: 190,
        depth: 0.32,
        thick: BOARD_THICKNESS,
        layerMix: 0.55,
        boardW: this._size,
        boardD: this._size,
        margin: 0.075
      });

      // 一体模型：底板与阴刻纹样已在几何层面合并
      const wood = WOODS.pear;
      // 贴图走统一缓存，避免覆盖 _baseTex 时泄漏旧贴图
      if (this._baseTex) this._baseTex.dispose();
      this._baseTex = makeWoodTexture(wood);
      this._texKey = 'pear|board';   // 与 _applyMaterial 的 key 格式一致，免得白重建一次
      const baseTex = this._baseTex;
      this._mesh = new THREE.Mesh(geo, new THREE.MeshStandardMaterial({
        map: baseTex, bumpMap: baseTex, bumpScale: wood.bump * 1.5,
        roughness: wood.rough * 0.88, metalness: 0.03,
        side: THREE.DoubleSide
      }));
      this._mesh.castShadow = true;
      this._mesh.receiveShadow = true;
      this._group.add(this._mesh);
      this._base = this._mesh;

      // 演示态：自动旋转营造"模型在转"的建模感
      if (this._controls) {
        this._controls.autoRotateSpeed = 1.1;
        this._controls.target.set(0, 0, 0);
      }
      // 取景与视图状态统一交给 setView，保证按钮高亮与实际画面一致
      this._isDemo = true;
      this.setView(this._view || '3d');
    },

    /** 换一版：重新随机生成演示纹样并重建模型 */
    rerollDemo() {
      if (!this._ready) { if (!this.init()) return; }
      // 重新随机 seed → 生成全新纹样 → 重建
      this._demoSeed = undefined;
      this._spinManual = false;   // 换新模型后恢复默认自转
      // 先移除现有演示模型（注意不要再触发 _buildDemo，这里直接清 _group）
      // 贴图由 _baseTex 持有并按木材缓存，不能在这里 dispose ——
      // material.map 与 _baseTex 是同一对象，会造成重复释放
      if (this._mesh) {
        this._group.remove(this._mesh);
        this._mesh.geometry.dispose();
        if (this._mesh.material) this._mesh.material.dispose();
        this._mesh = null;
      }
      if (this._base && this._base !== this._mesh) {
        this._group.remove(this._base);
        this._base.geometry.dispose();
        if (this._base.material) this._base.material.dispose();
      }
      this._base = null;
      this._buildDemo();
    },

    /**
     * 生成程序化豆染纹样高度场（靛底白花）
     * 智能要点：
     *  1) 按「民族纹样语法」生成 —— 团花/菱格/连续带/涡旋 四种范式随机组合，
     *     每次 seed 不同即得不同纹样，避免每次进入都是同一张图。
     *  2) 参数化复杂度（花瓣数、环数、涡旋数），可随用户操作实时演化。
     *  3) 蜡染特征：边缘做不规则抖动 + 冰裂纹，模拟手工蘸蜡的肌理。
     */
    _demoHeightField(seed) {
      const S = 300;
      if (seed === undefined) seed = Math.floor(Math.random() * 1e9);
      // 确定性伪随机（同一 seed 结果稳定，便于复现）
      let _s = seed >>> 0;
      const rnd = () => {
        _s = (_s * 1664525 + 1013904223) >>> 0;
        return _s / 4294967296;
      };
      const ri = (a, b) => a + rnd() * (b - a);

      const cv = document.createElement('canvas');
      cv.width = cv.height = S;
      const g = cv.getContext('2d');

      // 靛蓝底 + 轻微不匀（手工染布的色差）
      g.fillStyle = '#1B2A4A';
      g.fillRect(0, 0, S, S);
      for (let i = 0; i < 26; i++) {
        g.fillStyle = 'rgba(255,255,255,' + (0.012 + rnd() * 0.022).toFixed(3) + ')';
        const rr = ri(24, 90);
        g.beginPath();
        g.arc(rnd() * S, rnd() * S, rr, 0, Math.PI * 2);
        g.fill();
      }

      const cx = S / 2, cy = S / 2;
      const style = Math.floor(rnd() * 4);      // 四种范式
      const petals = [6, 8, 10, 12][Math.floor(rnd() * 4)];
      const rings = 2 + Math.floor(rnd() * 3);

      g.strokeStyle = '#F2EFE9';
      g.fillStyle = '#F2EFE9';
      g.lineCap = 'round';

      // ---------- 范式 0/1：团花（中心对称）----------
      if (style <= 1) {
        const rBase = ri(58, 76);
        g.lineWidth = 5;
        g.beginPath(); g.arc(cx, cy, rBase, 0, Math.PI * 2); g.stroke();
        g.lineWidth = 3;
        g.beginPath(); g.arc(cx, cy, rBase * 0.62, 0, Math.PI * 2); g.stroke();

        // 花瓣（椭圆/水滴交替，增加变化）
        for (let i = 0; i < petals; i++) {
          const a = (i / petals) * Math.PI * 2 + ri(0, 0.2);
          const px = cx + Math.cos(a) * rBase * 0.42;
          const py = cy + Math.sin(a) * rBase * 0.42;
          const rx = ri(11, 18), ry = rx * ri(0.42, 0.68);
          g.beginPath();
          if (style === 0) {
            g.ellipse(px, py, rx, ry, a, 0, Math.PI * 2);
          } else {
            // 水滴形
            g.moveTo(px + Math.cos(a) * rx, py + Math.sin(a) * rx);
            g.quadraticCurveTo(
              px + Math.cos(a + 1.1) * rx * 1.7, py + Math.sin(a + 1.1) * rx * 1.7,
              px - Math.cos(a) * rx, py - Math.sin(a) * rx);
            g.quadraticCurveTo(
              px + Math.cos(a - 1.1) * rx * 0.5, py + Math.sin(a - 1.1) * rx * 0.5,
              px + Math.cos(a) * rx, py + Math.sin(a) * rx);
          }
          g.fill();
        }
        // 花心（多层）
        g.beginPath(); g.arc(cx, cy, ri(9, 16), 0, Math.PI * 2); g.fill();
        if (style === 1) {
          g.fillStyle = '#1B2A4A';
          g.beginPath(); g.arc(cx, cy, ri(4, 7), 0, Math.PI * 2); g.fill();
        }

        // 外圈锯齿纹带
        g.strokeStyle = '#F2EFE9';
        const teeth = 20 + Math.floor(rnd() * 12);
        g.lineWidth = 3.4;
        for (let i = 0; i < teeth; i++) {
          const a = (i / teeth) * Math.PI * 2;
          const r1 = rBase + 16, r2 = rBase + 34;
          g.beginPath();
          g.moveTo(cx + Math.cos(a) * r1, cy + Math.sin(a) * r1);
          g.lineTo(cx + Math.cos(a + 0.14) * r2, cy + Math.sin(a + 0.14) * r2);
          g.lineTo(cx + Math.cos(a + 0.28) * r1, cy + Math.sin(a + 0.28) * r1);
          g.stroke();
        }
        g.lineWidth = 3;
        g.beginPath(); g.arc(cx, cy, rBase + 48, 0, Math.PI * 2); g.stroke();
      }

      // ---------- 范式 2：菱格骨架 ----------
      if (style === 2) {
        const cell = ri(46, 62);
        g.lineWidth = 4.5;
        for (let k = -3; k <= 3; k++) {
          g.beginPath();
          g.moveTo(k * cell, 0); g.lineTo(k * cell + S, S);
          g.stroke();
          g.beginPath();
          g.moveTo(k * cell, S); g.lineTo(k * cell + S, 0);
          g.stroke();
        }
        // 交点饰花
        g.fillStyle = '#F2EFE9';
        for (let i = 0; i < 7; i++) {
          for (let j = 0; j < 7; j++) {
            const px = i * cell + (j % 2 ? cell / 2 : 0);
            const py = j * cell * 0.86;
            if (px > S + cell || py > S + cell) continue;
            if (rnd() < 0.42) {
              g.beginPath();
              for (let k = 0; k < 4; k++) {
                const a = (k / 4) * Math.PI * 2 + Math.PI / 4;
                const r = ri(7, 12);
                const vx = px + Math.cos(a) * r, vy = py + Math.sin(a) * r;
                k === 0 ? g.moveTo(vx, vy) : g.lineTo(vx, vy);
              }
              g.closePath(); g.fill();
            }
          }
        }
        // 中央团花压阵
        g.lineWidth = 4;
        g.beginPath(); g.arc(cx, cy, 40, 0, Math.PI * 2); g.stroke();
        g.beginPath(); g.arc(cx, cy, 24, 0, Math.PI * 2); g.stroke();
        g.fillStyle = '#F2EFE9';
        for (let i = 0; i < 6; i++) {
          const a = (i / 6) * Math.PI * 2;
          g.beginPath();
          g.ellipse(cx + Math.cos(a) * 17, cy + Math.sin(a) * 17, 10, 6, a, 0, Math.PI * 2);
          g.fill();
        }
      }

      // ---------- 范式 3：涡旋连续纹 ----------
      if (style === 3) {
        const arms = 3 + Math.floor(rnd() * 4);
        g.lineWidth = 5;
        for (let i = 0; i < arms; i++) {
          const a0 = (i / arms) * Math.PI * 2;
          g.beginPath();
          for (let t = 0; t <= 120; t++) {
            const t2 = t / 120;
            const ang = a0 + t2 * Math.PI * 1.9;
            const rad = 16 + t2 * 122;
            const x = cx + Math.cos(ang) * rad;
            const y = cy + Math.sin(ang) * rad;
            t === 0 ? g.moveTo(x, y) : g.lineTo(x, y);
          }
          g.stroke();
        }
        // 中心圆 + 外环点饰
        g.fillStyle = '#F2EFE9';
        g.beginPath(); g.arc(cx, cy, 12, 0, Math.PI * 2); g.fill();
        g.lineWidth = 3;
        for (let i = 0; i < 28; i++) {
          const a = (i / 28) * Math.PI * 2;
          const r = 140;
          g.beginPath();
          g.arc(cx + Math.cos(a) * r, cy + Math.sin(a) * r, i % 2 ? 3.4 : 2, 0, Math.PI * 2);
          g.fill();
        }
        g.beginPath(); g.arc(cx, cy, 132, 0, Math.PI * 2); g.stroke();
      }

      // ---------- 边饰：四角折线（所有范式共用，强化"器物感"）----------
      g.strokeStyle = '#F2EFE9';
      g.lineWidth = 4;
      [[0, 0], [S, 0], [0, S], [S, S]].forEach(([ox, oy]) => {
        const sx = ox === 0 ? 1 : -1, sy = oy === 0 ? 1 : -1;
        for (let i = 0; i < 4; i++) {
          const d = 16 + i * 15;
          g.beginPath();
          g.moveTo(ox + sx * d, oy + sy * (d + 20));
          g.lineTo(ox + sx * (d + 20), oy + sy * d);
          g.lineTo(ox + sx * (d + 38), oy + sy * (d + 20));
          g.stroke();
        }
      });

      // ---------- 蜡染冰裂纹（手工蘸蜡的肌理特征）----------
      g.lineWidth = 1.2;
      g.strokeStyle = 'rgba(242,239,233,.5)';
      const cracks = 14 + Math.floor(rnd() * 10);
      for (let i = 0; i < cracks; i++) {
        let x = rnd() * S, y = rnd() * S;
        g.beginPath();
        g.moveTo(x, y);
        const segs = 3 + Math.floor(rnd() * 4);
        for (let s = 0; s < segs; s++) {
          x += ri(-34, 34); y += ri(-34, 34);
          g.lineTo(x, y);
        }
        g.stroke();
      }

      // ---------- 转高度场：白花=凸 ----------
      const data = g.getImageData(0, 0, S, S).data;
      const field = new Float32Array(S * S);
      for (let p = 0, i = 0; p < field.length; p++, i += 4) {
        const lum = 0.299 * data[i] + 0.587 * data[i + 1] + 0.114 * data[i + 2];
        field[p] = lum / 255;
      }
      return { w: S, h: S, data: blur(field, S, S, 1) };
    },

    /** 依据当前参数重建网格 */
    rebuild() {
      if (!this._heightData) return;
      if (!this._ready && !this.init()) return;

      this._isDemo = false;   // 立即退出演示态，提示条随 _showStage 一并隐藏
      this.clearMesh();

      const hf = this._heightData;
      // ★ 同样先翻成后端档位再查表：这两张表都是「越大越简」的老顺序。
      const beTol = TOLERANCE_FLIP[this._tolerance] ?? 2;
      const tol = TOLERANCE_PX[beTol] || 2.1;
      // 后端档位越高（越简），分段数越低
      const segments = [220, 190, 165, 135, 105][beTol] || 165;

      const boardW = this._size, boardD = this._size;

      // 底板 + 纹样阴刻，合并为单一闭合实体（导出的 STL 即此完整模型）
      const geo = buildReliefGeometry(hf.data, hf.w, hf.h, {
        segments,
        depth: this._depth / 10,       // mm → cm
        thick: BOARD_THICKNESS,
        layerMix: (this._layers - 1) / 4,
        boardW, boardD,
        margin: 0.075                  // 四周留7.5% 未刻边框
      });

      // 单一 Mesh：底板与阴刻纹样已在几何层面合并
      // 材质与贴图由 _applyMaterial 按木材统一管理，此处不重复创建
      this._mesh = new THREE.Mesh(geo, null);
      this._mesh.castShadow = true;
      this._mesh.receiveShadow = true;
      this._applyMaterial();
      this._group.add(this._mesh);
      this._base = this._mesh;   // 一体模型，_base 指向同一对象（兼容分解视图等逻辑）

      // 若用户处于分解视图，新几何需按当前状态重新展开
      if (this._explode) this._applyExplode();

      // 真实模型建成后：退出演示态，停止自动旋转
      this._isDemo = false;
      this._spinManual = false;

      // 相机取景：交给 setView 统一处理，避免覆盖用户当前选择的视图
      // 缩放区间由自适应基准推导（见 _applyZoomLimits），不要在这里写死尺寸倍数
      this._applyZoomLimits();
      this.setView(this._view || '3d');

      this._showStage(this._view);
      this.updateSpec();
    },

    _applyMaterial() {
      if (!this._mesh) return;
      const wood = WOODS[this._wood] || WOODS.pear;
      const solid = this._mode === 'solid';
      // 贴图三种：board（平板刨板）/ turned（车木横向年轮）/ straight（顺纹）。
      //   ★ 立体件选哪种由**后端给的造型家族**决定，前端不硬编造型名 ——
      //     否则后端一改注册表，这里就静默走错分支（"贴反了"很难从现象定位）。
      //       lathe / stack / plate → turned：回转面，u 绕器身一圈，只能要横向年轮
      //       figure               → straight：多壳体拼合的人像，要竖向顺纹
      //     见 makeWoodTexture 的函数头（两边是一对反过来的坑）。
      const fam = (solid && this._shapeMap && this._shapeMap[this._shape])
          ? this._shapeMap[this._shape].family : '';
      const grain = !solid ? 'board' : (fam === 'figure' ? 'straight' : 'turned');
      // 换木材 / 换形态 / 换造型分支才重建贴图，避免每次调材质都 new 一张
      //   CanvasTexture 造成 GPU 内存泄漏。
      const texKey = this._wood + '|' + grain;
      if (this._texKey !== texKey || !this._baseTex) {
        if (this._baseTex) this._baseTex.dispose();   // 释放旧贴图
        this._baseTex = makeWoodTexture(wood, grain !== 'board', grain === 'straight');
        this._texKey = texKey;
      }
      const tex = this._baseTex;
      // 各向异性过滤：曲面（尤其器身两侧掠射角）上木纹的竖纹会被三线性过滤糊掉，
      //   一糊就"纹理不清晰"。开到硬件上限，年轮和纤维线才立得住。
      if (this._renderer && this._renderer.capabilities) {
        const maxAniso = this._renderer.capabilities.getMaxAnisotropy();
        if (maxAniso && tex.anisotropy !== maxAniso) {
          tex.anisotropy = maxAniso;
          tex.needsUpdate = true;
        }
      }
      // 立体件与平板的材质分开给 —— 两处成因不同：
      //  · 平板是平面，bump 只是刀痕质感（刻板本来就该有），保留强凹凸。
      //  · 立体件也**给一点** bump（0.42 倍）：车木器的年轮本身就是一圈圈浅沟，
      //    没有这层起伏，纯色差在柔光下会糊成"陶土"（用户反馈"木质纹理不清晰"）。
      //    但只能给一点点 —— 给到平板那么大（1.6 倍），512px 的条带在曲面上会被
      //    放大成一片片起伏，又回到"揉皱的纸"。
      //    ⚠️ 这个 0.42 是配**车木版贴图**（锯齿年轮，见 makeWoodTexture）用的；
      //      若把贴图换回正弦版，必须重调 —— 正弦的大尺度渐变会被 bump 放大。
      //  · repeat：回转体取 3（u 绕器身一圈、v 走一条母线，3 圈年轮最像车出来的）；
      //    顺纹取 2 —— 人像上每个零件按各自周长摊一整张贴图，3 圈在细胳膊/细腿上
      //    会密成"条纹衫"（实测最直观的差别就在四肢）。
      //  · roughness 压到 0.78 倍：木器不该反光。
      // ★★ roughness 压低到 0.62（原 0.78）：木器不该反光，但**完全不给高光会
      //   变成塑料**——打磨过的木头是有一层柔和的丝光的。
      // ★★★ MeshStandardMaterial → MeshPhysicalMaterial（2026-10-17「成品表面不够精美」）：
      //   Standard 只有 GGX 各向同性高光 ⇒ 木头看起来像塑料。Physical 才有：
      //     · anisotropy：**顺纹丝光**。木头被剖开后沿纹理方向有一层拉长的柔光，
      //       这是「像木头」与「像塑料」最直接的分水岭。
      //       ★ 注意别和上面的 tex.anisotropy（各向异性**过滤**）搞混 ——
      //         那是抑制掠射角糊掉的采样技巧，早已开到硬件上限；
      //         这里说的是 BRDF 层面的高光拉伸，此前**从未实现**。
      //     · clearcoat：**极薄**的一层清漆 = 上过一遍木蜡油/生漆的手感。
      //       必须给得很薄（0.18/0.42）：给厚了立刻变成塑料或汽车漆。
      //     · envMapIntensity：抬暗部。没有环境光时背面是死黑，木纹再细也读不出。
      const rp = grain === 'straight' ? 2 : 3;
      tex.repeat.set(solid ? rp : 2, solid ? rp : 2);
      // ★★ bumpScale 0.34 → 0.16（原 0.52 → 再前是 0.1456 那一档的上一版）：
      //   清漆层（clearcoat）提供的是「光泽」，bump 提供的是「凹凸」，两者叠加会过头。
      //   实测 0.0952 的凹凸让表面看着像粗陶而不是打磨过的木头。
      //   ⚠️ bump 是从贴图灰度求法线的，**木纹的明暗差越大、法线越狂** —— 提亮 grain
      //   之后（见 WOODS）同一档 bumpScale 的观感已经明显变缓，这是配套改动的另一半。
      const bumpScale = solid
          ? wood.bump * (grain === 'straight' ? 0.16 : 0.13)
          : wood.bump * 1.6;
      // ★★ 哑光（用户需求：「哑光木纹」）：立体件从 0.55 抬到 **0.78 倍**。
      //   0.55 那一档实测 roughness≈0.34，画面上有明显的丝光 ⇒ 读成「上了清漆的
      //   摆件」，不是「手工木雕」。0.78 档≈0.48，才是哑光木胎的手感。
      //   ⚠️ 抬粗糙度会**同时**削弱 anisotropy 与 clearcoat 的可见度
      //   （它们都是镜面项，粗糙底会把它们糊掉）—— 所以下面把它们略抬，
      //   不是简单地把三个「精美」参数调小就完事。
      const rough = this._wire ? 0.4 : wood.rough * (solid ? 0.78 : 0.80);
      // ★★★ 手工木雕的**硬棱角**（用户需求：「保留雕刻硬棱角，不要过度圆滑」）。
      //   flatShading = 每个三角面自己算法线 ⇒ 面的转折处出现硬边高光，
      //   这正是凿出来的木雕与「光滑曲面」的分水岭。
      //   ⚠️ 为什么开在**材质**上而不是几何上：改几何（toNonIndexed/减面）
      //   会牵连闭合与切片，一动就是大手术；flatShading 是纯着色，
      //   零几何代价，且随时可退。
      //   ⚠️ 面数必须够高才好看：低面数 + flatShading = 明显的多面体棱线（像水晶）；
      //   高面数 + flatShading = 细密的凿痕面（像手工木雕）。所以只在 solid 下开。
      const faceted = solid && !this._wire;

      // 复用材质对象，仅改属性，避免反复 new Material 泄漏
      const mat = this._mesh.material;
      if (mat && mat.isMeshPhysicalMaterial) {
        mat.map = tex;
        mat.bumpMap = tex;
        mat.bumpScale = bumpScale;
        mat.roughness = rough;
        mat.metalness = this._wire ? 0.15 : 0.03;
        mat.anisotropy = solid ? 0.70 : 0.20;
        mat.anisotropyRotation = grain === 'straight' ? Math.PI / 2 : 0;
        // ★ clearcoat 0.18 → 0.30：以前给不厚是因为**没有 envMap**（clearcoat 只是
        //   一层没有东西可反射的镜面，给厚了只会把木色洗白）。有了 PMREM 环境之后
        //   它才真正是「上了一遍木蜡油」的那道薄光，0.30 才是打磨件该有的量。
        //   ⚠️ 抬粗糙度后要把 anisotropy/clearcoat **略抬**（哑光底会把镜面项糊掉，
        //   不抬就等于白抬粗糙度、三个「精美」参数一起消失）。
        mat.clearcoat = solid ? 0.22 : 0.04;
        // ★ flatShading 必须在改needsUpdate 之前设好，且要标 needsUpdate=true
        //   （它会改 shader 的 FLAT_SHADED define，不重编译就一直沿用旧的）。
        mat.flatShading = faceted;
        mat.clearcoatRoughness = 0.38;
        // ★★ 显式给 envMap：scene.environment 只对「新建时就在场景里」的材质生效，
        //   而这里的 mesh 是反复重建的（改参数就 _rebuildCurrent）。r160 上
        //   scene.environment 会在材质 compile 时被读走，材质复用/重建的时序不保证
        //   每次都拿到 ⇒ 直接把 envMap 挂在材质上，才是**确定生效**的那条路。
        mat.envMap = this._envRT ? this._envRT.texture : null;
        mat.envMapIntensity = 0.85;
        mat.color.setHex(this._wire ? 0x9fb8c8 : 0xffffff);
        mat.wireframe = this._wire;
        mat.needsUpdate = true;
        return;
      }
      this._mesh.material = new THREE.MeshPhysicalMaterial({
        map: tex,
        bumpMap: tex,
        bumpScale: bumpScale,
        roughness: rough,
        metalness: this._wire ? 0.15 : 0.03,
        anisotropy: solid ? 0.70 : 0.20,
        // 顺纹贴图的纤维是竖向的（u 方向），高光要**沿纤维方向**拉伸 ⇒ 旋转 90°。
        anisotropyRotation: grain === 'straight' ? Math.PI / 2 : 0,
        clearcoat: solid ? 0.22 : 0.04,
        // ★ 手工木雕硬棱角（见上面 faceted 的说明）：纯着色，零几何代价。
        flatShading: faceted,
        clearcoatRoughness: 0.38,
        // ★ 见上面「复用材质」分支的说明：envMap 必须显式挂，不能只靠
        //   scene.environment（材质反复重建时那条路不保证每次都拿到）。
        envMap: this._envRT ? this._envRT.texture : null,
        envMapIntensity: 0.85,
        color: this._wire ? 0x9fb8c8 : 0xffffff,
        wireframe: this._wire,
        side: THREE.DoubleSide
      });
    },

    // ---------- 导出 ----------

    /** 导出 STL（毫米单位，可直接切片） */
    /**
     * 导出 STL（3D 打印用）
     * 优先走后端：保证导出的是服务端那份已校验闭合的模型（cm→mm 单位转换
     * 也由后端统一处理）。后端不可用时回退到前端本地拼装。
     */
    async exportSTL() {
      if (!this._mesh) { this.toast('请先选择纹样生成模型'); return; }
      if (this._mode === 'solid') { await this._exportSolidSTL(); return; }

      if (this._sourceURL && !this._isDemo) {
        try {
          const img = this._sourceImg || await this._loadImageEl(this._sourceURL);
          this._sourceImg = img;
          const blob = await this._imgToBlob(img);
          const fd = new FormData();
          fd.append('image', blob, 'pattern.png');
          // 与建模请求同一套换算：两处都用 UI 索引，发请求时才翻
          fd.append('tolerance', String(TOLERANCE_FLIP[this._tolerance] ?? 2));
          fd.append('depth', String(this._depth));
          fd.append('layers', String(this._layers));
          fd.append('boardW', String(this._size));
          fd.append('boardD', String(this._size));
          fd.append('toolRadius', String(this._toolRadius != null ? this._toolRadius : 0.8));
          fd.append('bevel', String(this._bevel != null ? this._bevel : 1.2));
          // ★ 必须与 requestCarveBoard 传同一套字段。
          // 曾漏掉 presetKey：后端在 presetKey 缺省时不应用任何刻刀预设，
          // 于是导出的是「默认刀法 + 滑杆值」的模型，与屏幕上用当前刀法算出的
          // 那块不是同一个 —— 实测 X-Max-Carve 0.2644(chisel) vs 0.1946(无预设)，
          // 刻纹深度差 36%，打印出来跟预览不符。
          fd.append('presetKey', String(this._presetKey || 'flat'));
          await resolveApi();
          const r = await fetch(api('/api/carve/stl'), { method: 'POST', body: fd });
          if (r.status === 422) {
            const err = await readJson(r);
            this.toast('参数超出可制造范围：' + (((err && err.issues) || [])[0] || ''));
            return;
          }
          if (!r.ok) throw await httpError(r);
          const buf = await r.arrayBuffer();
          this._downloadBlob(new Blob([buf], { type: 'model/stl' }), 'carved_board.stl');
          const closed = r.headers.get('X-Closed') === '1';
          this.toast(closed ? 'STL 已导出（闭合流形，可直接打印）' : 'STL 已导出');
          return;
        } catch (err) {
          console.warn('[刻板] 后端导出失败，回退前端:', err);
        }
      }

      // ---- 回退：前端本地导出 ----
      try {
        const g = this._mesh.geometry;
        const pos = g.attributes.position;
        const index = g.index;
        const SCALE = 10; // cm → mm
        const triCount = index.count / 3;
        const buf = new ArrayBuffer(84 + triCount * 50);
        const view = new DataView(buf);
        const header = new Uint8Array(buf, 0, 80);
        const txt = 'Binary STL - SRXZ 3D刻板工坊';
        for (let i = 0; i < txt.length; i++) header[i] = txt.charCodeAt(i);
        view.setUint32(80, triCount, true);

        let off = 84;
        const pA = new THREE.Vector3(), pB = new THREE.Vector3(), pC = new THREE.Vector3();
        const cb = new THREE.Vector3(), ab = new THREE.Vector3();

        for (let i = 0; i < triCount; i++) {
          const ia = index.array[i * 3], ib = index.array[i * 3 + 1], ic = index.array[i * 3 + 2];
          pA.set(pos.getX(ia), pos.getY(ia), pos.getZ(ia));
          pB.set(pos.getX(ib), pos.getY(ib), pos.getZ(ib));
          pC.set(pos.getX(ic), pos.getY(ic), pos.getZ(ic));
          cb.subVectors(pC, pB);
          ab.subVectors(pA, pB);
          cb.cross(ab).normalize();
          view.setFloat32(off, cb.x, true);
          view.setFloat32(off + 4, cb.y, true);
          view.setFloat32(off + 8, cb.z, true);
          off += 12;
          [pA, pB, pC].forEach(p => {
            view.setFloat32(off, p.x * SCALE, true);
            view.setFloat32(off + 4, p.y * SCALE, true);
            view.setFloat32(off + 8, p.z * SCALE, true);
            off += 12;
          });
          view.setUint16(off, 0, true); off += 2;
        }

        const blob = new Blob([buf], { type: 'model/stl' });
        this._download(blob, this._safeName() + '_刻板.stl');
        this.toast('STL 已导出（毫米单位，可直接3D打印）');
      } catch (e) {
        console.error(e);
        this.toast('导出失败：' + e.message);
      }
    },

    /** 导出当前视图 PNG */
    exportPNG() {
      if (!this._renderer || !this._mesh) { this.toast('请先选择纹样生成模型'); return; }
      try {
        // 临时切到3D 视图渲染
        const prev = this._view;
        this.setView('3d');
        this._renderer.render(this._scene, this._camera);
        this._renderer.domElement.toBlob(blob => {
          if (blob) {
            this._download(blob, this._safeName() + '_预览图.png');
            this.toast('预览图已保存');
          } else this.toast('图片导出失败');
        }, 'image/png');
        if (prev === 'src') this._view = 'src';
      } catch (e) {
        console.error(e);
        this.toast('图片导出失败');
      }
    },

    _safeName() {
      const n = this._pattern && this._pattern.name ? this._pattern.name : '纹样';
      return String(n).replace(/[\\/:*?"<>|]/g, '');
    },

    _download(blob, filename) {
      const url = URL.createObjectURL(blob);
      const a = document.createElement('a');
      a.href = url;
      a.download = filename;
      document.body.appendChild(a);
      a.click();
      document.body.removeChild(a);
      setTimeout(() => URL.revokeObjectURL(url), 1500);
    },

    /** 提交制作：把当前配置写入订单摘要并提示 */
    openOrder() {
      if (!this._mesh) { this.toast('请先选择纹样生成刻板模型'); return; }
      let msg;
      if (this._mode === 'solid') {
        const m = this._solidMeta || {};
        const s = this._solid || {};
        const nm = ((this._shapeMap || {})[this._shape] || {}).name || this._shape;
        msg = '【立体工件订单】' + nm + '｜底 ' + (m.baseW || 0).toFixed(1) + '×'
          + (m.baseW || 0).toFixed(1) + 'cm 正方体｜总高 '
          + ((m.baseH || 0) + (m.height || 0)).toFixed(1) + 'cm｜'
          + (WOODS[this._wood] || {}).name + '｜浮雕 ' + Number(s.relief || 0).toFixed(1)
          + 'mm｜' + ((m.faceCount || 0)).toLocaleString() + '面'
          + (m.closed ? '｜闭合流形' : '｜未闭合');
      } else {
        const p = this._pattern || {};
        const faces = Math.round(this._mesh.geometry.index.count / 3);
        msg = '【刻板订单】' + (p.name || '自定义纹样') + '｜' +
          this._size + '×' + this._size + 'cm｜' + (WOODS[this._wood] || {}).name + '｜' +
          '深' + this._depth.toFixed(1) + 'mm｜' + this._layers + '层｜' +
          faces.toLocaleString() + '面';
      }
      this.toast(msg, 5200);
      if (typeof showToast === 'function') showToast(msg);
    },

    toast(msg, dur) {
      if (typeof showToast === 'function') { showToast(msg); return; }
      console.log('[print3d]', msg);
    }
  };

  // ==================== 对外暴露 ====================

  // 替换 index.html 中的占位桩，并重放加载期间挂起的调用
  const prev = global.print3d;
  global.print3d = print3d;

  if (prev && prev._stub && Array.isArray(prev._pending)) {
    // 产品类型要**先**重放：用户可能在引擎就绪前就点了「立体摆件 / 从图片生成」，
    // 若先跑 loadPatternById，它会按当时还是 flat 的形态建一块平板刻板。
    // ⚠️ 同时认 setProduct 与 setMode：setProduct 是现在的 UI 入口，
    //   setMode 是编程接口（历史恢复、调试台）—— 两者都要能重放。
    for (const method of ['setProduct', 'setMode']) {
      let hit = false;
      for (let i = prev._pending.length - 1; i >= 0; i--) {
        const [name, args] = prev._pending[i];
        if (name === method && args[0]) {
          try { print3d[method](args[0]); } catch (e) { console.warn(e); }
          hit = true;
          break;
        }
      }
      if (hit) break;      // setProduct 优先（它语义更全，能覆盖 setMode 的场景）
    }
    // 再处理纹样选择：加载期间用户已选过纹样则优先用它
    for (let i = prev._pending.length - 1; i >= 0; i--) {
      const [name, args] = prev._pending[i];
      if (name === 'loadPatternById' && args[0]) {
        try { print3d.loadPatternById(args[0]); } catch (e) { console.warn(e); }
        break;
      }
    }
  }
  // 若脚本加载时已停留在刻板页，直接挂载场景
  const pg = document.getElementById('page-print3d');
  if (pg && pg.classList.contains('active')) setTimeout(() => print3d.onShow(), 60);

  // 页面切换时挂载/卸载场景
  const origNavigate = global.navigateTo;
  if (typeof origNavigate === 'function' && !origNavigate.__print3dHooked) {
    const hooked = function (page, e) {
      const r = origNavigate.apply(this, arguments);
      if (page === 'print3d') setTimeout(() => print3d.onShow(), 120);
      else print3d.onHide();
      return r;
    };
    hooked.__print3dHooked = true;
    global.navigateTo = hooked;
  }

  // 上传入口（脚本以 module 延迟执行，DOM 已就绪，但仍做一次兜底检查）
  const bindUpload = () => {
    const up = document.getElementById('print3dUpload');
    if (up && !up.__bound) {
      up.__bound = true;
      up.addEventListener('change', e => {
        const f = e.target.files && e.target.files[0];
        if (f) print3d.loadFromFile(f);
        e.target.value = '';
      });
    }
  };
  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', bindUpload);
  } else {
    bindUpload();
  }

  // 窗口尺寸变化自适应
  let rt;
  window.addEventListener('resize', () => {
    clearTimeout(rt);
    rt = setTimeout(() => {
      const pg = document.getElementById('page-print3d');
      if (!pg || !pg.classList.contains('active')) return;
      print3d.resize();
      // 宽高比变了 → 自适应取景距离跟着变；用户的缩放比例保留
      if (print3d._mesh) print3d._refitZoom(print3d._zoomPct);
    }, 160);
  });

})(window);

// ★ 这里的导出必须从 IIFE 挂到 window 上的实例取引用，**不能**直接写
//   `export { print3d }` —— print3d 是上面 IIFE 的局部变量（第 603 行 const），
//   顶层作用域看不到它。直接导出会在模块「链接阶段」抛
//     SyntaxError: Export 'print3d' is not defined in module
//   这是链接期错误，整个模块会被丢弃、一行都不执行，于是 index.html 里的
//   占位桩永远不会被真实引擎替换，3D 刻板页表现为「一直提示引擎加载中」。
const print3dExport = window.print3d;
export default print3dExport;
export { print3dExport as print3d };
