/**
 * 一体式阴刻刻板几何验证（**前端本地回退**路径）
 * 检查：底板+凹槽合并为单一闭合实体 / 阴刻方向正确 / 边缘平滑衔接 / 无破面
 *
 * 覆盖范围说明：后端建模路径由 board_engine.py 的自检（S2 几何 / S4 网格质量）
 * 覆盖；本脚本针对的是**后端不可用时的前端本地回退建模**（buildReliefGeometry），
 * 那是后端自检够不到的唯一代码路径，故独立保留。
 *
 * 用法：node verify_board_geometry.mjs（需与本文件同级存在 three.module.js）
 */
import { readFileSync } from 'fs';
import { fileURLToPath } from 'url';
import { dirname, join } from 'path';
import * as THREE from './three.module.js';

// 从本文件位置推导目标源码，不要写死绝对路径 —— 否则换台机器/克隆到别处必炸
// （本项目明确要求跨平台可部署，pattern-img 目录改拼音就是为此）。
const HERE = dirname(fileURLToPath(import.meta.url));
const SRC = readFileSync(join(HERE, 'print3d-studio.js'), 'utf8');
let fail = 0;
const ck = (n, c, d = '') => { console.log((c ? '  [OK] ' : '  [FAIL] ') + n + (d ? ' - ' + d : '')); if (!c) fail++; };

// 注入 THREE 并暴露内部函数
globalThis.document = { getElementById: () => null, createElement: () => ({ getContext: () => null }), addEventListener: () => {} };
globalThis.window = globalThis;
globalThis.addEventListener = () => {};

let patched = SRC
  .replace(/^import \* as THREE from 'three';\s*$/m, 'const THREE = globalThis.__T;')
  .replace(/^import \{ OrbitControls \} from '\.\/OrbitControls\.module\.js';\s*$/m, 'const OrbitControls = class {};')
  // 剥离顶层 ESM 导出语句。
  // 注意：这里**必须用通用规则**，不能写死 `export default print3d;` / `export { print3d };` ——
  // 那两个写法本身就引用不到 IIFE 内部的 print3d（会导致浏览器报
  // "Export 'print3d' is not defined in module"），已改为从 window 取引用后导出。
  // 写死旧写法会让本脚本的剥离静默失效，eval 时抛 SyntaxError。
  .replace(/^\s*export\s+default\s+[\w$.]+;\s*$/gm, '')
  .replace(/^\s*export\s*\{[^}]*\};\s*$/gm, '')
  .replace('global.print3d = print3d;', 'global.print3d = print3d; global.__T2 = { buildReliefGeometry, mergeGeometries, BOARD_THICKNESS };');
globalThis.__T = THREE;
eval(patched);
const { buildReliefGeometry, BOARD_THICKNESS } = globalThis.__T2;

console.log('\n=== 1. 几何生成 ===');
// 模拟纹样高度场：中心圆形白花（凸=高）
const S = 128;
const field = new Float32Array(S * S);
for (let y = 0; y < S; y++) for (let x = 0; x < S; x++) {
  const dx = x - S / 2, dy = y - S / 2;
  const r = Math.hypot(dx, dy);
  field[y * S + x] = (r < 30) ? 1 : 0;   // 中心圆形花纹
}

const geo = buildReliefGeometry(field, S, S, {
  segments: 60, depth: 0.3, thick: 1.8, layerMix: 0.5,
  boardW: 15, boardD: 15, margin: 0.075
});

const tri = geo.index.count / 3;
const vert = geo.attributes.position.count;
ck('生成成功', tri > 0 && vert > 0, vert + ' 顶点 / ' + tri + ' 面');

// 无 NaN
let nan = 0;
const pa = geo.attributes.position.array;
for (let i = 0; i < pa.length; i++) if (!Number.isFinite(pa[i])) nan++;
ck('无 NaN 坐标', nan === 0, nan + ' 个');

// 索引合法
let bad = 0;
for (const i of geo.index.array) if (i < 0 || i >= vert) bad++;
ck('索引无越界', bad === 0);

console.log('\n=== 2. 阴刻方向（顶面必须向下凹陷）===');
// 只统计顶面区域（y > -板厚+0.01，即排除底面与侧壁下缘）
const BOT_Y = -BOARD_THICKNESS;
let minTopY = Infinity, maxTopY = -Infinity;
for (let i = 1; i < pa.length; i += 3) {
  if (pa[i] <= BOT_Y + 0.01) continue;          // 底面/下缘，排除
  minTopY = Math.min(minTopY, pa[i]);
  maxTopY = Math.max(maxTopY, pa[i]);
}
ck('顶面基准 y=0 存在（板面）', Math.abs(maxTopY) < 0.02, 'maxY=' + maxTopY.toFixed(4));
ck('存在向下凹陷 y<0', minTopY < -0.05, 'minTopY=' + minTopY.toFixed(4) + ' cm');
ck('凹陷深度符合设定(0.3cm)', Math.abs(minTopY + 0.3) < 0.08, '实际 ' + Math.abs(minTopY).toFixed(3));
ck('底面 = -板厚', Math.abs(BOT_Y) === 1.8);

// 中心（花纹处）应低于边缘
let centerY = Infinity, edgeY = -Infinity;
for (let i = 0; i < pa.length; i += 3) {
  const x = pa[i], z = pa[i + 2], y = pa[i + 1];
  if (y <= BOT_Y + 0.01) continue;             // 排除底面
  const r = Math.hypot(x, z);
  if (r < 2) centerY = Math.min(centerY, y);  // 中心花纹
  if (r > 7) edgeY = Math.max(edgeY, y);       // 四周留边
}
ck('中心(花纹)低于边缘(留边)', centerY < edgeY - 0.1,
  `中心 y=${centerY.toFixed(3)} < 边缘 y=${edgeY.toFixed(3)}`);

console.log('\n=== 3. 一体式合并结构 ===');
// 合并后应含 顶面(细分) + 侧壁(环×2) + 底面(4顶点)
const expectedSideVerts = 4 * 61 * 2;  // ring = 4*seg, 每点2顶点
// 先算好阈值再拼消息：写成 `vert + ' > ' + expectedSideVerts + 4` 会因为
// 字符串拼接把 488 变成 "4884"（数值比较用的却是 488+4=492），
// 于是打印出「3962 > 4884」这种「数字自相矛盾却标 OK」的假绿。
const sideVertsMin = expectedSideVerts + 4;
ck('侧壁顶点数正确', vert > sideVertsMin, vert + ' > ' + sideVertsMin);
// 尺寸 = 成品尺寸
geo.computeBoundingBox();
const bx = geo.boundingBox.max.x - geo.boundingBox.min.x;
const bz = geo.boundingBox.max.z - geo.boundingBox.min.z;
ck('X 尺寸 = 成品尺寸 15cm', Math.abs(bx - 15) < 0.1, bx.toFixed(2) + ' cm');
ck('Z 尺寸 = 成品尺寸 15cm', Math.abs(bz - 15) < 0.1, bz.toFixed(2) + ' cm');
ck('Y 尺寸 = 板厚 1.8cm', Math.abs((geo.boundingBox.max.y - geo.boundingBox.min.y) - 1.8) < 0.1,
  (geo.boundingBox.max.y - geo.boundingBox.min.y).toFixed(2) + ' cm');

console.log('\n=== 4. 闭合性（每条边应恰好被2个三角形共享）===');
const edges = new Map();
const idx = geo.index.array;
for (let t = 0; t < idx.length; t += 3) {
  const a = idx[t], b = idx[t + 1], c = idx[t + 2];
  [[a, b], [b, c], [c, a]].forEach(([p, q]) => {
    const k = p < q ? p + '_' + q : q + '_' + p;
    edges.set(k, (edges.get(k) || 0) + 1);
  });
}
let boundary = 0, over = 0;
edges.forEach(v => { if (v === 1) boundary++; if (v > 2) over++; });
ck('无开放边界（模型封闭）', boundary === 0, boundary + ' 条边只被用1次');
ck('无非流形边（未被3次以上共用）', over === 0, over + ' 条边');

console.log('\n=== 5. 边缘平滑衔接 ===');
// 板边附近（顶面高度）应趋近 0（smoothstep 衰减生效），排除底面
let edgeMaxAbs = 0;
for (let i = 0; i < pa.length; i += 3) {
  const x = pa[i], z = pa[i + 2], y = pa[i + 1];
  if (y <= BOT_Y + 0.01) continue;             // 排除底面/侧壁下缘
  if (Math.abs(x) > 7.45 || Math.abs(z) > 7.45) edgeMaxAbs = Math.max(edgeMaxAbs, Math.abs(y));
}
ck('板边处凹陷已衰减至~0', edgeMaxAbs < 0.02, '最大 |y| = ' + edgeMaxAbs.toFixed(4));

console.log('\n=== 6. 法线朝向 ===');
let downNormals = 0, upNormals = 0;
const na = geo.attributes.normal.array;
for (let i = 1; i < na.length; i += 3) {
  if (na[i] > 0.5) upNormals++;
  if (na[i] < -0.5) downNormals++;
}
ck('底面法线朝下', downNormals > 0, downNormals + ' 个顶点');
ck('存在法线朝上的顶面', upNormals > 0, upNormals + ' 个顶点');

console.log('\n' + '='.repeat(46));
console.log(fail === 0 ? '全部通过 —— 一体式阴刻刻板几何正确' : fail + ' 项失败');
process.exit(fail ? 1 : 0);
