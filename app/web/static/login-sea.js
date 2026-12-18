/**
 * 登录页背景：巴拿马型散货船 + 流光溢彩的海面
 *
 * 用 three.js 写，但**本地引入**（/static/three.module.min.js）——
 * 这套工具要在船岸离线场景下能用，Tailwind 当初就是为此本地化的，
 * 背景再挂个 CDN 等于把那条保证拆了。
 *
 * 三条底线：
 *   1. 尊重 prefers-reduced-motion —— 只渲染一帧静止画面
 *   2. 没有 WebGL 就整块放弃，露出 CSS 渐变兜底，不能留白屏
 *   3. 只在登录页加载；离开页面就停渲染，别让风扇转着
 */
import * as THREE from './three.module.min.js';

const canvas = document.getElementById('sea');
if (!canvas) throw new Error('没有 #sea');

/* ================= 时段光影 =================
   按**真实北京时间**取光，不是浏览器本地时区 —— 这套工具的使用者按北京时间
   作业，人在外地打开登录页，看到的也该是此刻北京的天色。

   几个关键帧之间做线性插值，所以天色是连续变的，不会到点就跳一档。
   颜色都压在界面的冷灰蓝家族里：主色 blue-600 对应白天的海蓝，
   日出日落给暖金，夜里收成深蓝 —— 「流光」始终只出现在反光上。 */
const KEYS = [
  { h: 0.0,                                          // 子夜
    skyTop:'#061223', skyHor:'#12293f', warm:'#1e3d5c',
    deep:'#04101d', shallow:'#0a1e33', crest:'#154263',
    glow:'#4d8ec0', hull:'#061220', sun:[-0.25,0.30,-0.92], spec:0.13, irid:0.24 },
  { h: 5.2,                                          // 破晓前
    skyTop:'#06101f', skyHor:'#17304c', warm:'#3c4463',
    deep:'#030b16', shallow:'#081c31', crest:'#164263',
    glow:'#4a8fb8', hull:'#050f1c', sun:[-0.45,0.12,-0.88], spec:0.16, irid:0.24 },
  { h: 6.6,                                          // 日出
    skyTop:'#123049', skyHor:'#5d5f74', warm:'#e08a4a',
    deep:'#071c30', shallow:'#124058', crest:'#2b6f86',
    glow:'#e6a860', hull:'#0a1826',
    sun:[-0.62,0.16,-0.77], spec:0.30, irid:0.34 },
  { h: 9.0,                                          // 上午
    skyTop:'#123c60', skyHor:'#4a7fa3', warm:'#c9a978',
    deep:'#062238', shallow:'#0f4463', crest:'#2a7896',
    glow:'#5fd0dd', hull:'#0b1c2c', sun:[-0.42,0.52,-0.74], spec:0.26, irid:0.30 },
  { h: 12.5,                                         // 正午
    skyTop:'#17517e', skyHor:'#6fa3c4', warm:'#d9c39a',
    deep:'#08283f', shallow:'#13506f', crest:'#3389a6',
    glow:'#6fe0e8', hull:'#0d2131', sun:[-0.10,0.85,-0.52], spec:0.32, irid:0.26 },
  { h: 16.8,                                         // 午后
    skyTop:'#164366', skyHor:'#7a9ab4', warm:'#dcb884',
    deep:'#07243a', shallow:'#124966', crest:'#2f7d99',
    glow:'#66d4dd', hull:'#0c1e2e', sun:[0.34,0.46,-0.82], spec:0.28, irid:0.30 },
  { h: 18.7,                                         // 日落
    skyTop:'#1a3450', skyHor:'#8a6a63', warm:'#e8944a',
    deep:'#08202f', shallow:'#1a4457', crest:'#4a7f8a',
    glow:'#f0b070', hull:'#101c28', sun:[0.66,0.14,-0.74], spec:0.34, irid:0.40 },
  { h: 20.2,                                         // 入夜
    skyTop:'#0a1a2e', skyHor:'#243c56', warm:'#5a4a56',
    deep:'#040e1b', shallow:'#0a2338', crest:'#173f5c',
    glow:'#5590bd', hull:'#060f1b', sun:[0.42,0.20,-0.88], spec:0.16, irid:0.24 },
  { h: 24.0,                                         // 回到子夜，接缝要能接上
    skyTop:'#061223', skyHor:'#12293f', warm:'#1e3d5c',
    deep:'#04101d', shallow:'#0a1e33', crest:'#154263',
    glow:'#4d8ec0', hull:'#061220', sun:[-0.25,0.30,-0.92], spec:0.13, irid:0.24 },
];

function beijingHour() {
  // Intl 拿北京时间的钟点；拿不到就退回本地钟点，至少别崩
  try {
    const s = new Intl.DateTimeFormat('en-GB', {
      timeZone: 'Asia/Shanghai', hour: '2-digit', minute: '2-digit', hour12: false,
    }).format(new Date());
    const [hh, mm] = s.split(':');
    return (+hh % 24) + (+mm || 0) / 60;
  } catch (e) {
    const d = new Date();
    return d.getHours() + d.getMinutes() / 60;
  }
}

/* 在两个关键帧之间插值。颜色用 THREE.Color.lerpColors 原地写进传入的实例，
   这样着色器的 uniform 对象不用换，也不用重编译。 */
const _ca = new THREE.Color(), _cb = new THREE.Color();
function lerpHex(out, a, b, t) {
  _ca.set(a); _cb.set(b);
  out.copy(_ca).lerp(_cb, t);
}

function sampleLighting(hour, target) {
  let i = 0;
  while (i < KEYS.length - 2 && hour >= KEYS[i + 1].h) i++;
  const A = KEYS[i], B = KEYS[i + 1];
  const span = (B.h - A.h) || 1;
  const t = Math.min(1, Math.max(0, (hour - A.h) / span));

  for (const k of ['skyTop', 'skyHor', 'warm', 'deep', 'shallow', 'crest', 'glow', 'hull']) {
    lerpHex(target[k], A[k], B[k], t);
  }
  target.sun.set(
    A.sun[0] + (B.sun[0] - A.sun[0]) * t,
    A.sun[1] + (B.sun[1] - A.sun[1]) * t,
    A.sun[2] + (B.sun[2] - A.sun[2]) * t,
  ).normalize();
  target.spec = A.spec + (B.spec - A.spec) * t;
  target.irid = A.irid + (B.irid - A.irid) * t;
  return target;
}

// 所有颜色实例常驻，只改内容不换对象 —— uniform 不用重编译
const C = {
  deep:    new THREE.Color('#06182c'),
  shallow: new THREE.Color('#0d3352'),
  crest:   new THREE.Color('#1d6b8c'),
  glow:    new THREE.Color('#4dd0e1'),
  warm:    new THREE.Color('#e8b563'),
  skyTop:  new THREE.Color('#0a1f36'),
  skyHor:  new THREE.Color('#274a68'),
  hull:    new THREE.Color('#04101f'),
};
const LIGHT = {
  skyTop: C.skyTop, skyHor: C.skyHor, warm: C.warm,
  deep: C.deep, shallow: C.shallow, crest: C.crest, glow: C.glow, hull: C.hull,
  sun: new THREE.Vector3(-0.35, 0.55, -0.75),
  spec: 0.28, irid: 0.30,
};

let renderer;
try {
  renderer = new THREE.WebGLRenderer({
    canvas, antialias: true, alpha: false, powerPreference: 'low-power',
  });
} catch (e) {
  // 拿不到 WebGL：让 CSS 渐变兜底，别把页面弄成一片白
  canvas.style.display = 'none';
  document.documentElement.classList.add('no-sea');
  throw e;
}

// 高分屏没必要按 3 倍像素跑，船岸的笔记本更没必要
renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 1.75));
renderer.outputColorSpace = THREE.SRGBColorSpace;

const scene = new THREE.Scene();
const camera = new THREE.PerspectiveCamera(52, 1, 0.5, 4000);
// 视线抬高一点，把地平线压到画面偏下 —— 登录框落在天上，海在底下
camera.position.set(0, 9, 46);
camera.lookAt(0, 30, -260);

/* ================= 天空：一张跟着相机的大平面 ================= */
const sky = new THREE.Mesh(
  new THREE.PlaneGeometry(2600, 1200),
  new THREE.ShaderMaterial({
    depthWrite: false,
    uniforms: {
      uTop: { value: C.skyTop },
      uHorizon: { value: C.skyHor },
      uWarm: { value: C.warm },
    },
    vertexShader: `
      varying vec2 vUv;
      void main(){ vUv = uv; gl_Position = projectionMatrix * modelViewMatrix * vec4(position,1.0); }`,
    fragmentShader: `
      uniform vec3 uTop; uniform vec3 uHorizon; uniform vec3 uWarm;
      varying vec2 vUv;
      void main(){
        // 竖直方向从冷蓝渐变到地平线，地平线附近压一道暖光
        float t = pow(clamp(vUv.y, 0.0, 1.0), 1.35);
        vec3 col = mix(uHorizon, uTop, t);
        float band = exp(-pow((vUv.y - 0.30) * 7.0, 2.0));
        col += uWarm * band * 0.42;
        gl_FragColor = vec4(col, 1.0);
      }`,
  })
);
sky.position.set(0, 150, -700);
scene.add(sky);

/* ================= 海面：层叠正弦 + 虹彩反光 ================= */
const uniforms = {
  uTime:    { value: 0 },
  uDeep:    { value: C.deep },
  uShallow: { value: C.shallow },
  uCrest:   { value: C.crest },
  uGlow:    { value: C.glow },
  uWarm:    { value: C.warm },
  uFog:     { value: C.skyHor },
  uSunDir:   { value: LIGHT.sun },
  uSpec:     { value: 0.28 },
};

// 顶点着色器里要用同一个波形算解析法线，所以抽成函数复用
const WAVE_GLSL = `
  float swell(vec2 p, float t){
    float h = 0.0;
    h += sin(p.x*0.055 + p.y*0.021 + t*0.55) * 1.00;
    h += sin(p.x*-0.031 + p.y*0.079 + t*0.83) * 0.55;
    h += sin(p.x*0.117 + p.y*-0.098 + t*1.21) * 0.27;
    h += sin(p.x*-0.19 + p.y*-0.14 + t*1.63) * 0.13;
    h += sin(p.x*0.33 + p.y*0.27 + t*2.10) * 0.06;
    return h;
  }
  vec3 swellNormal(vec2 p, float t){
    float e = 0.9;
    float hx = swell(p + vec2(e,0.0), t) - swell(p - vec2(e,0.0), t);
    float hz = swell(p + vec2(0.0,e), t) - swell(p - vec2(0.0,e), t);
    return normalize(vec3(-hx, 2.0*e, -hz));
  }`;

const sea = new THREE.Mesh(
  new THREE.PlaneGeometry(1400, 1400, 190, 190),
  new THREE.ShaderMaterial({
    uniforms,
    vertexShader: `
      uniform float uTime;
      varying vec3 vWorld;
      varying vec3 vNrm;
      varying float vH;
      ${WAVE_GLSL}
      void main(){
        vec3 pos = position;
        vec2 p = pos.xy;                 // 平面建在 XY，稍后绕 X 转 -90°
        float h = swell(p, uTime);
        pos.z += h;
        vH = h;
        vNrm = swellNormal(p, uTime);
        vec4 world = modelMatrix * vec4(pos, 1.0);
        vWorld = world.xyz;
        gl_Position = projectionMatrix * viewMatrix * world;
      }`,
    fragmentShader: `
      uniform float uTime;
      uniform vec3 uDeep, uShallow, uCrest, uGlow, uWarm, uFog;
      uniform vec3 uSunDir;
      uniform float uSpec;
      varying vec3 vWorld;
      varying vec3 vNrm;
      varying float vH;
      void main(){
        vec3 n = normalize(vNrm);
        vec3 viewDir = normalize(cameraPosition - vWorld);

        // 菲涅尔：越贴着水面看，反光越强 —— 「流光」主要挂在这一项上
        float fres = pow(1.0 - max(dot(n, viewDir), 0.0), 3.2);

        // 基础水色：波谷深、波峰亮
        vec3 col = mix(uDeep, uShallow, smoothstep(-1.4, 1.5, vH));
        col = mix(col, uCrest, smoothstep(0.9, 2.0, vH) * 0.55);

        // 虹彩：随位置与时间缓慢偏移的色相，但只在青—蓝绿—暖金这一段里摆，
        // 免得整片海变成迪厅球。
        float phase = vWorld.x*0.010 + vWorld.z*0.006 + uTime*0.11;
        vec3 irid = 0.5 + 0.5*cos(6.28318*(vec3(0.00,0.28,0.58) + phase));
        irid = mix(uGlow, uWarm, smoothstep(0.35, 0.95, irid.r*0.5 + irid.g*0.5));
        col = mix(col, irid, fres*0.42);

        // 高光：顺着法线的一点镜面，让浪尖有实体感
        vec3 lightDir = normalize(uSunDir);
        float spec = pow(max(dot(reflect(-lightDir, n), viewDir), 0.0), 42.0);
        col += vec3(1.0) * spec * uSpec;
        col += uGlow * fres * 0.18;

        // 越远越融进天色，海面才不是一条硬边
        float fog = smoothstep(120.0, 620.0, length(vWorld.xz - cameraPosition.xz));
        col = mix(col, uFog, fog*0.85);

        gl_FragColor = vec4(col, 1.0);
      }`,
  })
);
sea.rotation.x = -Math.PI / 2;
sea.position.y = 0;
scene.add(sea);

/* ================= Panamax 剪影 =================
   不做带明暗的 3D 船模 —— 那个尺度上只会做成一张廉价的示意图。
   剪影是几何：一条干净的轮廓线，靠形状被认出来。
   按巴拿马型的特征取形：约 225m 船长、艏楼抬高、艉部生活区、
   四台甲板吊（散货船最常见的配置）。 */
function panamaxShape() {
  const L = 225;          // 船长
  const s = new THREE.Shape();

  // 从艉到艏，沿水线走
  s.moveTo(0, 0);
  s.lineTo(L * 0.90, 0);          // 船底
  s.lineTo(L * 0.965, 2.2);       // 首柱前倾
  s.lineTo(L, 7.0);               // 艏锚区
  s.lineTo(L * 0.985, 9.5);
  s.lineTo(L * 0.90, 9.5);        // 艏楼平台
  s.lineTo(L * 0.885, 12.5);      // 艏楼二级台阶
  s.lineTo(L * 0.78, 12.5);
  s.lineTo(L * 0.765, 9.5);
  s.lineTo(L * 0.34, 9.5);        // 主甲板

  // 艉部生活区（accommodation block）
  s.lineTo(L * 0.34, 15.0);
  s.lineTo(L * 0.10, 15.0);
  s.lineTo(L * 0.10, 27.0);
  s.lineTo(L * 0.055, 27.0);      // 烟囱微凸
  s.lineTo(L * 0.055, 29.5);
  s.lineTo(L * 0.145, 29.5);
  s.lineTo(L * 0.145, 27.0);
  s.lineTo(L * 0.255, 27.0);
  s.lineTo(L * 0.255, 15.0);
  s.lineTo(L * 0.34, 15.0);

  s.lineTo(0, 9.5);               // 艉楼
  s.closePath();
  return s;
}

function craneShape(x, base, h) {
  // 甲板吊：一根 mast + 两根斜拉杆，够认出来就行
  const s = new THREE.Shape();
  const w = 0.9;
  s.moveTo(x - w, base);
  s.lineTo(x - w, base + h);
  s.lineTo(x + w, base + h);
  s.lineTo(x + w, base);
  s.closePath();
  const boom = new THREE.Shape();
  boom.moveTo(x, base + h * 0.72);
  boom.lineTo(x + 26, base + h + 7);
  boom.lineTo(x + 26, base + h + 5);
  boom.lineTo(x, base + h * 0.72 - 1.6);
  boom.closePath();
  return [s, boom];
}

const ship = new THREE.Group();
const hullMat = new THREE.MeshBasicMaterial({ color: C.hull, fog: false });

ship.add(new THREE.Mesh(new THREE.ShapeGeometry(panamaxShape()), hullMat));

// 四台甲板吊，分布在货舱区
[0.40, 0.51, 0.62, 0.73].forEach(f => {
  craneShape(225 * f, 9.5, 13).forEach(sh => {
    ship.add(new THREE.Mesh(new THREE.ShapeGeometry(sh), hullMat));
  });
});

// 放在地平线附近、偏左 —— 登录框居中，船靠一边才不打架。
// 距离要够远：近了就不是「海平线上的一条船」，而是一坨黑影。
ship.position.set(-330, 0.2, -1150);
ship.scale.setScalar(1.0);
scene.add(ship);

/* ================= 尺寸与渲染循环 ================= */
function resize() {
  const w = window.innerWidth, h = window.innerHeight;
  renderer.setSize(w, h, false);
  camera.aspect = w / h;
  camera.updateProjectionMatrix();
}
resize();
window.addEventListener('resize', resize);

const reduced = window.matchMedia('(prefers-reduced-motion: reduce)').matches;

/* 把当前北京时间的天色写进 uniform。颜色实例是原地改的，
   着色器不用重编译，所以每帧调也没有代价。 */
function applyClock() {
  sampleLighting(beijingHour(), LIGHT);
  uniforms.uSpec.value = LIGHT.spec;
  hullMat.color.copy(LIGHT.hull);
  // 把现在几点标出来 —— 不写出来就没人知道这画面为什么是这个色
  const tag = document.getElementById('sea-clock');
  if (tag) {
    const h = beijingHour();
    const hh = String(Math.floor(h)).padStart(2, '0');
    const mm = String(Math.round((h % 1) * 60)).padStart(2, '0');
    tag.textContent = `北京时间 ${hh}:${mm}`;
  }
}
applyClock();
// 天色变得慢，一分钟校一次就够；页面一直开着也能跟着走
setInterval(applyClock, 60000);

let raf = 0;
function frame(now) {
  raf = requestAnimationFrame(frame);
  uniforms.uTime.value = now * 0.001;
  // 船在水里缓慢起伏，不是死贴在天上的贴纸
  ship.position.y = 0.2 + Math.sin(uniforms.uTime.value * 0.5) * 0.35;
  renderer.render(scene, camera);
}

if (reduced) {
  // 静止一帧：构图与天色都保留，动画去掉
  uniforms.uTime.value = 6.0;
  renderer.render(scene, camera);
} else {
  document.addEventListener('visibilitychange', () => {
    if (document.hidden) {
      cancelAnimationFrame(raf); raf = 0;
    } else if (!raf) {
      raf = requestAnimationFrame(frame);
    }
  });
  raf = requestAnimationFrame(frame);
}