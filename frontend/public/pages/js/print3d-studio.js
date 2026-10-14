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
  const WOODS = {
    pear:    { name: '梨木',   base: 0xC89B63, grain: 0x8A5F32, rough: 0.62, bump: 0.28, ring: 0.55 },
    cherry:  { name: '樱桃木', base: 0xA9683E, grain: 0x6B3A1E, rough: 0.58, bump: 0.32, ring: 0.75 },
    walnut:  { name: '胡桃木', base: 0x6B4A32, grain: 0x3E2A18, rough: 0.66, bump: 0.38, ring: 0.9  },
    bamboo:  { name: '竹材',   base: 0xD4BC7C, grain: 0x9C8442, rough: 0.52, bump: 0.18, ring: 0.35 }
  };

  const TOLERANCE_LABEL = ['极致精细', '精细', '标准', '简练', '概括'];
  // 轮廓简化阈值（越大越简）
  const TOLERANCE_PX = [0.9, 1.4, 2.1, 3.2, 4.8];

  const BOARD_THICKNESS = 1.8;   // 木板厚度 cm
  const MAX_GRID = 420;          // 位图最大边长，控制计算量

  // ==================== 图像处理工具 ====================

  /** 把图片加载进离屏 canvas 并做归一化（限制最大边长） */
  function imageToCanvas(img) {
    const iw = img.naturalWidth || img.width;
    const ih = img.naturalHeight || img.height;
    if (!iw || !ih) return null;
    const scale = Math.min(1, MAX_GRID / Math.max(iw, ih));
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

  /** Image → PNG Blob（供上传后端） */
  function imageToBlob(img) {
    return new Promise((res, rej) => {
      const cv = imageToCanvas(img);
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

  /** 用 Canvas 画程序化木纹贴图 */
  function makeWoodTexture(wood) {
    const S = 512;
    const cv = document.createElement('canvas');
    cv.width = cv.height = S;
    const ctx = cv.getContext('2d');

    const base = new THREE.Color(wood.base);
    const grain = new THREE.Color(wood.grain);
    const img = ctx.createImageData(S, S);

    for (let y = 0; y < S; y++) {
      for (let x = 0; x < S; x++) {
        // 年轮：沿 x 的正弦 + 噪声扰动
        const n1 = Math.sin(y * 0.045 + Math.sin(x * 0.012) * 2.4) * 0.5 + 0.5;
        const n2 = Math.sin(y * 0.11 + Math.cos(x * 0.03) * 1.6) * 0.5 + 0.5;
        const n3 = Math.sin(x * 0.008 + y * 0.002) * 0.5 + 0.5;
        let t = n1 * 0.55 + n2 * 0.28 + n3 * 0.17;
        t = Math.pow(t, 1.4) * wood.ring;

        const i = (y * S + x) * 4;
        img.data[i]     = Math.round(base.r * 255 * (1 - t) + grain.r * 255 * t);
        img.data[i + 1] = Math.round(base.g * 255 * (1 - t) + grain.g * 255 * t);
        img.data[i + 2] = Math.round(base.b * 255 * (1 - t) + grain.b * 255 * t);
        img.data[i + 3] = 255;
      }
    }
    ctx.putImageData(img, 0, 0);

    // 叠加细纹理丝（随机短线，模拟木纤维）
    ctx.globalAlpha = 0.08;
    ctx.strokeStyle = '#3a2410';
    ctx.lineWidth = 1;
    for (let i = 0; i < 900; i++) {
      const x = Math.random() * S, y = Math.random() * S;
      const len = 6 + Math.random() * 30;
      ctx.beginPath();
      ctx.moveTo(x, y);
      ctx.lineTo(x + (Math.random() - 0.5) * 6, y + len);
      ctx.stroke();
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
    _demoSeed: undefined,          // 演示纹样随机种子（每次"换一版"重新随机）
    _isDemo: false,               // 当前是否处于演示模型态（未选真实纹样）
    _spinManual: false,           // 演示态下用户是否已手动干预旋转
    _presets: null,               // 刻刀预设列表
    _presetKey: 'flat',           // 当前刻刀
    _history: [],                 // 几何来源历史栈
    _histIdx: -1,                 // 当前历史指针
    _HIST_MAX: 20,                // 历史栈容量
    _heightData: null, _pattern: null, _sourceURL: '',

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
      const sc = key.shadow.camera;
      sc.left = -30; sc.right = 30; sc.top = 30; sc.bottom = -30; sc.near = 1; sc.far = 90;
      scene.add(key);

      const fill = new THREE.DirectionalLight(0xdce8ff, 0.5);
      fill.position.set(-18, 12, 10);
      scene.add(fill);

      const rim = new THREE.DirectionalLight(0xffd9a8, 0.45);
      rim.position.set(0, 8, -22);
      scene.add(rim);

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
        self._renderer.render(self._scene, self._camera);
      };
      if (!this._raf) tick();
    },

    /** 进入页面时调用 */
    onShow() {
      this._visible = true;
      if (!this._presets) this.loadPresets();
      this._syncHistoryBtns();
      if (!this._ready) {
        const ok = this.init();
        if (!ok) return;
        this.resize();
        if (this._heightData) this.rebuild();
        // 未选纹样 → 立刻渲染一个AI 演示刻板，页面一进来就有 3D 建模质感
        else this._buildDemo();
      } else {
        this.resize();
        // 场景已就绪但还没有真实模型时，补上演示模型
        if (!this._heightData && !this._isDemo && !this._mesh) this._buildDemo();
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
      requestAnimationFrame(() => this.resize());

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
      this.setView('3d');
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
        this._rebuildRemote();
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

    /** 防抖触发后端重建 */
    _scheduleRemote() {
      if (this._remoteTimer) clearTimeout(this._remoteTimer);
      this._remoteTimer = setTimeout(() => this._rebuildRemote(), 180);
    },

    /**
     * 用当前纹样图 + 参数请求后端重建刻板
     * 无纹样图（演示态）或无后端时回退本地建模。
     */
    async _rebuildRemote() {
      if (!this._group) return;
      // 演示态没有用户纹样图，调后端无意义
      if (!this._sourceURL || (this._isDemo && !this._pattern)) return;

      this._setLoading(true, '正在生成刻板模型…');
      try {
        const img = this._sourceImg || await this._loadImageEl(this._sourceURL);
        this._sourceImg = img;
        const r = await this.requestCarveBoard(img);
        const geo = this.parseGLB(r.buffer);
        this._applyCarveGeometry(geo, r.meta);
      } catch (err) {
        if (err.unmanufacturable) {
          this.toast('参数超出可制造范围：' + (err.issues[0] || ''));
          return;
        }
        console.warn('[刻板] 后端重建失败，回退本地:', err);
        if (this._heightData && this._heightData.w) this.rebuild();
        else this.toast('模型重建失败，已保留原模型');
      } finally {
        this._setLoading(false);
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

    /** 更新右侧工艺参数表 */
    updateSpec() {
      const set = (id, v) => { const e = document.getElementById(id); if (e) e.textContent = v; };
      const g = this._mesh && this._mesh.geometry;
      const faces = (g && g.index ? g.index.count / 3
        : g && g.attributes.position ? g.attributes.position.count / 3 : 0);
      set('print3dSpecSize', this._size + ' × ' + this._size + ' cm');
      set('print3dSpecThick', BOARD_THICKNESS.toFixed(1) + ' cm');
      set('print3dSpecDepth', this._depth.toFixed(1) + ' mm');
      set('print3dSpecLayer', this._layers + ' 层');
      set('print3dSpecMesh', faces ? Math.round(faces).toLocaleString() + ' 面' : '—');
      set('print3dSpecTime', faces ? Math.max(3, Math.round(faces / 4200) + 3) + ' 个工作日' : '—');
      const stat = document.getElementById('print3dMeshStat');
      if (stat) stat.textContent = faces ? Math.round(faces).toLocaleString() + ' 三角面' : '';
    },

    // ---------- 刻刀预设 ----------

    /**
     * 拉取后端刻刀预设列表并渲染成按钮组
     * 后端不可用时用本地兜底列表，保证功能可用
     */
    async loadPresets() {
      let list = null;
      try {
        const r = await fetch('/api/carve/presets');
        if (r.ok) list = (await r.json()).presets;
      } catch (e) {
        console.warn('[刻板] 预设接口不可用，使用内置列表');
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

    /** 压入一条历史（仅在有真实纹样时记录，演示态不入栈） */
    _pushHistory() {
      if (!this._sourceURL || this._isDemo) return;
      const snap = {
        depth: this._depth,
        layers: this._layers,
        tolerance: this._tolerance,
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
      this._depth = s.depth; this._layers = s.layers;
      this._tolerance = s.tolerance; this._wood = s.wood;
      this._size = s.size; this._toolRadius = s.toolRadius;
      this._bevel = s.bevel; this._presetKey = s.presetKey;
      this._syncParamLabels();
      this._renderPresets();
      this._syncHistoryBtns();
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
      const blob = await new Promise((res, rej) => {
        if (imageEl instanceof Blob) return res(imageEl);
        const cv = document.createElement('canvas');
        cv.width = imageEl.naturalWidth || imageEl.width;
        cv.height = imageEl.naturalHeight || imageEl.height;
        if (!cv.width || !cv.height) return rej(new Error('图片尺寸为 0'));
        cv.getContext('2d').drawImage(imageEl, 0, 0);
        cv.toBlob(b => (b ? res(b) : rej(new Error('图片编码失败'))), 'image/png');
      });

      const fd = new FormData();
      fd.append('image', blob, 'pattern.png');
      fd.append('tolerance', String(this._tolerance));
      fd.append('depth', String(this._depth));
      fd.append('layers', String(this._layers));
      fd.append('boardW', String(this._size));
      fd.append('boardD', String(this._size));
      fd.append('toolRadius', String(this._toolRadius != null ? this._toolRadius : 0.8));
      fd.append('bevel', String(this._bevel != null ? this._bevel : 1.2));
      fd.append('presetKey', String(this._presetKey || 'flat'));

      const r = await fetch('/api/carve/board', { method: 'POST', body: fd });
      if (r.status === 422) {
        // 制造可行性校验不通过 —— 明确告知原因，不静默产出坏模型
        const err = await r.json().catch(() => ({}));
        const e = new Error(err.error || 'unmanufacturable');
        e.issues = err.issues || [];
        e.unmanufacturable = true;
        throw e;
      }
      if (!r.ok) throw new Error('HTTP ' + r.status);
      const buf = await r.arrayBuffer();
      const meta = {
        buildMs: Number(r.headers.get('X-Build-Ms')) || 0,
        faceCount: Number(r.headers.get('X-Face-Count')) || 0,
        vertCount: Number(r.headers.get('X-Vert-Count')) || 0,
        closed: r.headers.get('X-Closed') === '1',
        cached: r.headers.get('X-Cache') === 'hit'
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
      let off = 12, json = null, bin = null;
      while (off < total) {
        const clen = dv.getUint32(off, true);
        const ctype = dv.getUint32(off + 4, true);
        const body = new Uint8Array(buffer, off + 8, clen);
        if (ctype === 0x4E4F534A) json = JSON.parse(td.decode(body));   // 'JSON'
        else if (ctype === 0x004E4942) bin = body;                      // 'BIN\0'
        off += 8 + clen + ((4 - (clen % 4)) % 4);                       // 4 字节对齐
      }
      if (!json || !bin) throw new Error('GLB 缺少 JSON 或 BIN 块');

      const prim = json.meshes[0].primitives[0];
      const read = (accIdx) => {
        const acc = json.accessors[accIdx];
        const bv = json.bufferViews[acc.bufferView];
        const comps = { 5126: 4, 5125: 4, 5123: 2 }[acc.componentType];
        const nComp = { VEC3: 3, VEC2: 2, SCALAR: 1 }[acc.type];
        const stride = nComp * comps;
        const base = (bv.byteOffset || 0) + (acc.byteOffset || 0);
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
      if (this._controls) {
        this._controls.minDistance = this._size * 0.5;
        this._controls.maxDistance = this._size * 6;
      }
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
        this._heightData = null;
        this.clearMesh();
        this._sourceURL = '';
        this.toast('该纹样暂无实拍图，请上传自定义纹样图生成模型');
      };
      img.src = candidates[0];
    },

    /** 上传自定义纹样图 */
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
      // 未选纹样时展示演示刻板，保持 3D 建模的真实质感
      if (!this._heightData) this._buildDemo();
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
      this._texKey = 'pear';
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
      const tol = TOLERANCE_PX[this._tolerance] || 2.1;
      // 简化度越高，分段数越低
      const segments = [220, 190, 165, 135, 105][this._tolerance] || 165;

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
      if (this._controls) {
        this._controls.minDistance = this._size * 0.5;
        this._controls.maxDistance = this._size * 6;
      }
      this.setView(this._view || '3d');

      this._showStage(this._view);
      this.updateSpec();
    },

    _applyMaterial() {
      if (!this._mesh) return;
      const wood = WOODS[this._wood] || WOODS.pear;
      // 贴图按木材缓存：换木材才重建，切线框/爆炸视图复用同一张，
      // 避免每次调材质都new 一张 CanvasTexture 造成 GPU 内存泄漏
      const texKey = this._wood;
      if (this._texKey !== texKey || !this._baseTex) {
        if (this._baseTex) this._baseTex.dispose();   // 释放旧贴图
        this._baseTex = makeWoodTexture(wood);
        this._texKey = texKey;
      }
      const tex = this._baseTex;

      // 复用材质对象，仅改属性，避免反复 new Material 泄漏
      const mat = this._mesh.material;
      if (mat && mat.isMeshStandardMaterial) {
        mat.map = tex;
        mat.bumpMap = tex;
        mat.bumpScale = wood.bump * 1.6;
        mat.roughness = this._wire ? 0.4 : wood.rough * 0.88;
        mat.metalness = this._wire ? 0.15 : 0.03;
        mat.color.setHex(this._wire ? 0x9fb8c8 : 0xffffff);
        mat.wireframe = this._wire;
        mat.needsUpdate = true;
        return;
      }
      this._mesh.material = new THREE.MeshStandardMaterial({
        map: tex,
        bumpMap: tex,
        bumpScale: wood.bump * 1.6,
        roughness: this._wire ? 0.4 : wood.rough * 0.88,
        metalness: this._wire ? 0.15 : 0.03,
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

      if (this._sourceURL && !this._isDemo) {
        try {
          const img = this._sourceImg || await this._loadImageEl(this._sourceURL);
          this._sourceImg = img;
          const blob = await this._imgToBlob(img);
          const fd = new FormData();
          fd.append('image', blob, 'pattern.png');
          fd.append('tolerance', String(this._tolerance));
          fd.append('depth', String(this._depth));
          fd.append('layers', String(this._layers));
          fd.append('boardW', String(this._size));
          fd.append('boardD', String(this._size));
          fd.append('toolRadius', String(this._toolRadius != null ? this._toolRadius : 0.8));
          fd.append('bevel', String(this._bevel != null ? this._bevel : 1.2));

          const r = await fetch('/api/carve/stl', { method: 'POST', body: fd });
          if (r.status === 422) {
            const err = await r.json().catch(() => ({}));
            this.toast('参数超出可制造范围：' + ((err.issues || [])[0] || ''));
            return;
          }
          if (!r.ok) throw new Error('HTTP ' + r.status);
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
      const p = this._pattern || {};
      const faces = Math.round(this._mesh.geometry.index.count / 3);
      const msg = '【刻板订单】' + (p.name || '自定义纹样') + '｜' +
        this._size + '×' + this._size + 'cm｜' + (WOODS[this._wood] || {}).name + '｜' +
        '深' + this._depth.toFixed(1) + 'mm｜' + this._layers + '层｜' +
        faces.toLocaleString() + '面';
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
    // 若加载期间用户已选过纹样，优先处理该选择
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
      if (pg && pg.classList.contains('active')) print3d.resize();
    }, 160);
  });

})(window);

export default print3d;
export { print3d };
