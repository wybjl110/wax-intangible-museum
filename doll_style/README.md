# Q 版玩偶参数层（doll_style）

这个文件夹是**玩偶模型**的全部参数层。你改玩偶模型，只改这里；
`board_engine.py`（刻板引擎 / 第一套模型）里**不再留任何玩偶模型的数值**。

---

## 1. 文件

| 文件 | 作用 |
|---|---|
| `doll_style.py` | ★ 你要改的就是这个文件。长相参数、默认值、比例判据、守卫阈值全在里面。 |
| `doll_preview.py` | 参数自查器。**改完先跑它**，不用启动后端、不用开浏览器。 |
| `README.md` | 本文件。改之前先读第 4 节「五条纪律」和第 5 节「常见坑」。 |

---

## 1.5 最短路径（改完只看这4 步）

```
① 编辑 doll_style.py（只改这个文件）
② 双击 start_server.bat 重启后端        ← 忘了这步＝改了没反应
③ 把 board_engine.py 的 SOLID_GEOM_VERSION += 1← 忘了这步＝永远返旧几何
④ 开浏览器看效果
```

想先自查（不碰后端、不用重启动）：

```bash
cd /d/webui/SRXZ/doll_style
C:/Users/yueyue/.workbuddy/binaries/python/envs/default/Scripts/python.exe doll_preview.py
```

它会打出全部参数、换算量（占头宽 % / 眼宽高比 / 鼻嘴间距…）和 6 条规则检查，
有错返回码 1。每条规则背后都是一个真踩过的坑，判据都用真实 σ / 真实眼窝推，
不是拍脑袋的常数。**它不能替代截图** —— 好不好看只能看图，它只挡低级错。

---

## 2. 怎么被加载的

`board_engine.py` 用 `importlib` 按**文件路径**加载它。历史上目录叫
「第二模型」（中文，不是合法 Python 包名，`from 第二模型.x import y` 是语法错误），
现按 ASCII 规范已改名 `doll_style/`；按路径加载的写法保留——参数层不是包，
这样加载可以脱离包结构，改文件名也不会破坏 import 链。

```python
# board_engine.py 顶部
_DOLL_STYLE_PATH = str(Path(__file__).resolve().parent / "doll_style" / "doll_style.py")
_spec = importlib.util.spec_from_file_location("doll_style", _DOLL_STYLE_PATH)
doll_style = importlib.util.module_from_spec(_spec)
sys.modules["doll_style"] = doll_style      # 必须先注册再 exec
_spec.loader.exec_module(doll_style)
```

⚠️ 模块名 `"doll_style"` 是**固定**的，别改。若同一进程里加载了两份模块对象，
就会有两份互不相等的 `STYLE_DOLL`，断言全部失效且不报错。

---

## 3. 文件里有什么（改哪一节看哪一节）

### 3.1 `STYLE_DOLL` —— 长相参数表（第 40 行起，唯一的「长相」入口）

一个 dict，key 是特征名，value 是数值或元组。几何生成器
（`_gen_figure`，在 `board_engine.py` 里）**只读这张表**，一个造型专属的
硬编码数字都不留。

最常改的几组（附「改它会连带影响什么」）。★ 数值已与文件里的当前值逐字核对
（2026-10-18 定稿），改完记得同步这张表。

| 组 | 参数 | 当前值 | 改它会连带影响 |
|---|---|---|---|
| **眼** | `eye_sep` | 0.430 | 两眼内缘间距（rad）。★ 不得< `eye_w`+余量，否则两压边在鼻梁连成一片 |
| | `eye_w` | 0.320 | 单眼宽 = 2×`eye_w`×头半径。> 0.43 会读成横贯长槽 |
| | `eye_up` / `eye_down` | 0.310 / 0.265 | 眼高、眼窝上缘 ty（= 0.400 + `eye_up`，眉必须高于它） |
| | `eye_r` | (0.185, 0.125) | 眼珠半径（横向, 纵向）。横向须≈ 眼窝的 58% |
| | `eye_depth` / `eye_bead` | 0.230 / 0.150 | ★★★ **一对**，见第 5 节第1 条（互相抵消） |
| | `eye_rim` | 0.016 | 眼睑压边。窗宽是**归一空间**，doll 眼距小，> 0.024 会在鼻梁连成一片 |
| | `lid_h` | 0.034 | 上眼睑褶。Q 版没有明显双眼皮，守卫阈值单列（`DOLL_FACE_DET_PCT`） |
| | `iris_r` / `iris_d` | 0.44 / 0.066 | 瞳孔大小与深度 |
| **眉** | `brow_y` | 0.790 | 眉高度。**必须 > `eye_up`+0.400**，否则眉压在眼窝里 |
| | `brow_w` | 0.360 | 眉宽。**必须 < `eye_sep`**，否则两眉在鼻梁叠成心形尖角 |
| | `brow_h` | 0.115 | 眉凸。守卫看的是「占头高 %」须落在 `DOLL_BROW_BAND` (3~7%) |
| | `brow_sig` / `brow_arch` | 0.022 / 0.032 | 眉的软硬与弯曲（参考图细弯眉：中央高两头低） |
| **鼻** | `nose_y` | 0.245 | 鼻中心高度。与 `mouth_y` 的间距须 > (σ和)×0.8 |
| | `nose_h` / `nose_w` | 0.075 / 0.130 | 鼻凸高度与宽度 |
| | `nose_sig` | 0.065 | 鼻的**纵向**扩散。★ < 0.05 会读成一根纵脊 |
| | `wing_h` / `wing_w` / `wing_off` | 0.125 / 0.085 / 1.85 | 鼻翼。`wing_off` 是鼻头边缘的倍数 |
| **嘴** | `mouth_y` | 0.115 | 嘴高度。与 `nose_y` 拉开（见上） |
| | `mouth_w` | 0.290 | 嘴宽（参考图 0.22~0.26 头宽） |
| | `mouth_h` / `mouth_sig` | 0.100 / 0.040 | 嘴的凹凸与纵向扩散 |
| | `mouth_curve` | 0.230 | 上翘的槽底曲线（带笑意） |
| | `bead_h` / `bead_off` / `bead_sig` | 0.128 / 0.044 / 0.024 | 唇珠。★ 纯凹槽形的嘴读不出来，必须「上唇凸+口缝凹+下唇凸」 |
| | `corner_h` / `corner_off` | 0.055 / 0.150 | 嘴角 |
| **脸型** | `flat` / `flat_lo` / `flat_hi` | 0.075 / 0.58 / 0.80 | 面部削平。★ 衰减用smoothstep，直线性会在端点形成横贯全脸的折角 |
| | `chin` | 0.038 | 下巴 |
| | `cheekbone_*` | y0.27/ th0.80 / w0.22 / h0.085 / sig0.048 | 颧骨。★ 陡度靠 `sig`、幅度靠 `h`；一味收窄 `sig` 会把颧骨压成刀刃 |
| | `cheek_*` | y0.18/ th0.46 / w0.32 / h0.05 / sig0.13 | 脸颊（宽而浅） |
| | `nasolab_*` | y0.185/ th0.28 / w0.22 / d0.082 / sig0.034 | 法令纹 |
| **头发** | `hair_t` / `hair_t_nb` | 0.16 / 0.14 | 头发壳厚度（后脑/侧发不同） |
| | `hair_edge` | (0.905, **0.850**, 0.600, 0.360) | 正面/侧面/后脑/底部发际线。★★ **侧面那档改过**：原 0.720 比正面低 0.185 ty ⇒鬓发在眼窝高度形成一条横贯全脸的横线（连错四轮才定位）。判据：`hair_edge[0] - hair_edge[1] ≤ 0.12` |
| | `hair_locks` / `lock_tip` / `lock_gap` | 5 / 0.045 / 0.075 | 刘海缕数、缕尖下垂量、根距 |
| | `ear_*` | y0.15/ th0.25 / h0.23 / sig0.09 | 耳朵 |

> 表里每一项都带血泪注释（写明「为什么是这个值」「改错会怎样」），改之前先读那行注释。

### 3.2 `DOLL_DEFAULTS` —— 造型默认值

`height 15.0 / size 2.62 / head 0.300 / legs 0.440 / chubby 1.08 / …`
必须与 `board_engine.py` 注册表**逐字一致**（那边是 `dict(doll_style.DOLL_DEFAULTS)`，
自检里有断言逐字校验，漂了会红）。

★ `legs` 只能是 `legs`，不是 `size`：躯干高度**只由 legs 决定**，`size` 是等比缩放。

### 3.3 `DOLL_RANGES` —— 数值区间

⚠️ 改区间时，**默认值必须仍能通过校验**。默认值越界 ⇒ 接口一律返 400，
而所有离线几何自检全绿（它们不走 `validate_solid`）—— 症状看着像「几何坏了」。

### 3.4 判据与阈值分档

| 常量 | 值 | 含义 |
|---|---|---|
| `DOLL_BANDS` | shoulder/head_span/crotch/torso | 人体比例判据（与 figure 分档） |
| `DOLL_HEAD_Y_STRETCH` | 1.02 | 头高÷ 头宽（Q 版圆头）。★ 同时决定头宽 |
| `DOLL_HEAD_SHAPE_BAND` | (0.98, 1.10) | 头高/头宽的合法区间 |
| `DOLL_FACE_THRESHOLDS` | pct 3.00 / step_mm 0.30 | 面部细节守卫阈值（净起伏 %头高 / 每采样 mm） |
| `DOLL_FACE_DET_PCT` | `{"上眼睑褶": 1.20}` | 单项覆盖阈值。Q 版没有明显双眼皮，用统一阈值会强制它可见 |
| `DOLL_BROW_BAND` | (3.0, 7.0) | 眉凸占头高 %。下界＝白模上不消失，上界＝够细不读成方杠 |

`_by_shape(表, shape, 默认)` 是共用骨架里**唯一**允许的分档入口。

★ **为什么眉判据是绝对区间、不是「眉凸 ≥ 眼窝深 × 0.95」**：
守卫的参照必须与被守卫项**同尺度**。眉在眼窝**上方**，二者不共享深度尺度——
用眼窝深当参照，会在每次加深`eye_depth` 时把眉顶上去（实测 0.170→0.190→0.240，
即头高 11.76%），截图是两道**粗横杠**，与参考图的细弯眉正好相反。
眼窝深现在只打印、不参与判定。

---

## 4. 五条纪律

1. **只改这个文件夹。** 第二个模型的任何数值都不该出现在 `board_engine.py`。
   万一发现那里有第二个模型的数字（`shape == "doll"` 的分支），搬过来。
2. **不写 `if shape == "doll"`。** 共用骨架里的分档一律走 `_by_shape(...)`。
   直接写分支会让共用代码里长出只服务单一模型的分支 —— 你一改就静默影响第一个模型。
3. **改完必须重启后端。** `start_server.bat` 双击重启。自检是**独立进程**，
   自检绿 ≠ 线上生效。
4. **改几何相关的东西必须 `SOLID_GEOM_VERSION += 1`**（在 `board_engine.py`）。
   缺了它：改完重启仍返**旧几何**，「改了没反应」且重启救不了。
5. **改完看退出码，不要只 grep FAIL 行。** 异常栈在 stderr，会被一起滤掉。
   全绿 ≠ 没问题。

---

## 5. 常见坑（都是这个项目真踩过的）

1. ★★★ **两个凹凸在同一处互相抵消**：眼窝 `-3.79mm` + 眼珠 `+4.74mm`
   ⇒ 净 `-0.35mm`。看起来「眼窝不够深」，其实是「珠把窝填平了」——
   一直加深 `eye_depth` 永远不生效，必须**同时降 `eye_bead`**。
   凡「加了幅度读数不动」，先查是否被邻近反向项抵消。
2. ★★★ **参数写进错误的那张风格表**：`STYLE_FIGURE` / `STYLE_DOLL` 是两张表。
   写错一张 ⇒ 新参数从未生效、读数恒定、几何看起来完全正常、**不报任何错**。
3. ★★★ **守卫阈值不得由「会被改的参数」推导**。所以阈值是写死的绝对值
   （`DOLL_FACE_THRESHOLDS`），参照只打印不判定。
4. ★★★ **自检里硬编码的实测值会静默过期**（如抄的 `_HEAD_R`）。别抄，按公式现算。
5. ★★ **Q 版圆头要改 `DOLL_HEAD_Y_STRETCH`，不是改头发**。它同时决定头宽、
   五官占头宽比、以及全部肩宽/头宽比判据。
6. ★★ **刘海压眼**：`hair_edge` 正面档（0.905）+ `lock_tip`。眼睛放大再多，
   刘海一压就只读出两条缝。
7. ★★ **「表面不精美」先查死参数**：`anisotropy` / `clearcoat` / `envMapIntensity`
   只通过反射环境起作用，没有 envMap 时一律零变化。
8. ★★★★ **「横贯全脸」类缺陷：先确认它在哪个几何体上**。这一条连错四轮
   （先后误判为眼睑褶刀刃 / 鼻嘴窗重叠 / 颧骨刀刃 / `flat` 的 clip 折角），
   根因是探针只取头壳体 `prt[0]`，元凶却在**头发壳体**上 —— 探针「证明没有」
   其实只是**取样范围错**。定位靠两个数值探针（环间半径台阶 + 逐特征A/B）
   加一个决定性对照实验（临时换发型 ⇒ 横线消失）。
9. ★★ **增减幅度会让次级五官连带判红**：那些守卫的阈值跟着参照漂了。
   必须**逐项重新标定**，不要放宽阈值了事。

---

## 6. 验证清单（改完照着跑）

```bash
cd /d/webui/SRXZ

# ① 自检 —— 必须看到 EXIT 0（627/627）
PYTHONPATH=/d/webui/SRXZ C:/Users/yueyue/.workbuddy/binaries/python/envs/default/Scripts/python.exe \
  -c "import board_engine as be; print('EXIT', be.selftest())"

# ② 几何指纹 —— figure / vase / bowl 必须一字不变（= 没碰第一个模型）
PYTHONPATH=/d/webui/SRXZ C:/Users/yueyue/.workbuddy/binaries/python/envs/default/Scripts/python.exe \
  .workbuddy/tmp/fingerprint.py

# ③ 前端离线兜底一致性 —— 必须 10/0
NODE_PATH=C:/Users/yueyue/.workbuddy/binaries/node/workspace/node_modules \
  C:/Users/yueyue/.workbuddy/binaries/node/versions/22.22.2-6/node.exe \
  .workbuddy/tmp/verify_shape_fallback.js
```

② 的判读：只有 `doll` 那一行该变。**`figure 216.2958` 是恒定基准**——
它变了就说明你（或别人）碰到了共用骨架里的东西，第一个模型被污染了。

★ **`SOLID_GEOM_VERSION` 当前是 9**。每次改`doll_style.py` 里的几何相关参数，
在 `board_engine.py` 里 +1（这是唯一一个必须离开本文件夹做的动作，因为缓存键
归共用骨架管）。不改它：改完重启仍返**旧几何**，「改了没反应」且重启救不了。

浏览器验证（`shot_shape.js`）必须**禁缓存**（全新 context + `cache-control: no-cache`），
看输出 `cached:false` 确认拿到的是新几何。
