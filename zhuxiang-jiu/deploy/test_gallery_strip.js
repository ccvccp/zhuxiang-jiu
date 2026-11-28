/* 功能测试: app.html 商品详情图集补丁(pidFromHash + loadGal 数据逻辑)
 * 模式: 从 html 正则抽取目标函数, mock window/fetch 执行断言(test_activity_back.js 同款)
 */
var fs = require("fs");
var html = fs.readFileSync("d:/网站架构设计/zhuxiang-jiu/app.html", "utf8");

function extract(name) {
  var m = html.match(new RegExp(
    "function " + name + "\\([\\s\\S]*?\\n  \\}"));
  if (!m) { throw new Error(name + " extract fail"); }
  return m[0];
}

var pass = 0, fail = 0;
function eq(label, got, want) {
  var ok = JSON.stringify(got) === JSON.stringify(want);
  if (ok) { pass++; } else { fail++; console.log("  FAIL " + label +
    "\n    got : " + JSON.stringify(got) + "\n    want: " + JSON.stringify(want)); }
}

var pidSrc = extract("pidFromHash");
var galSrc = extract("loadGal");

/* ---------- pidFromHash: 详情路由 pid 提取 ---------- */
var pf = new Function("location", pidSrc + "\nreturn pidFromHash;");

// 1. 合法 hash
eq("合法 pid", pf({ hash: "#/pages/product-detail/index?id=ZX42-2026L07" })(), "ZX42-2026L07");
// 2. pid 后带更多参数
eq("带参 pid", pf({ hash: "#/pages/product-detail/index?id=ZX53-2026Z01&from=hot" })(), "ZX53-2026Z01");
// 3. 编码过的 pid(空格等)
eq("编码 pid", pf({ hash: "#/pages/product-detail/index?id=ZX45%2D2026L05" })(), "ZX45-2026L05");
// 4. 非详情路由 -> null
eq("首页路由", pf({ hash: "#/pages/index/index" })(), null);
// 5. 无 hash -> null
eq("空 hash", pf({ hash: "" })(), null);

/* ---------- loadGal: 图集装配(main 优先/去重/image 兜底/失败空数组) ---------- */
function runLoadGal(apiProduct) {
  var GAL = {};
  var fetchCalls = [];
  var fetchMock = function (url) {
    fetchCalls.push(url);
    if (apiProduct === "REJECT") { return Promise.reject(new Error("net")); }
    return Promise.resolve({ json: function () { return Promise.resolve(apiProduct); } });
  };
  var fn = new Function("GAL", "fetch", galSrc + "\nreturn loadGal;");
  var loadGal = fn(GAL, fetchMock);
  return { promise: loadGal("ZX42-2026L07"), GAL: GAL, fetchCalls: fetchCalls };
}

// 6. 标准形态: product.images.main + gallery 3 张
var r = runLoadGal({ product: { images: {
  main: "/images/products/zx42-classic-front.jpg",
  gallery: ["/a.jpg", "/b.jpg", "/c.jpg"] } } });
r.promise.then(function (imgs) {
  eq("标准图集顺序", imgs,
    ["/images/products/zx42-classic-front.jpg", "/a.jpg", "/b.jpg", "/c.jpg"]);

  // 7. gallery 与 main 重复 -> 去重
  return runLoadGal({ product: { images: {
    main: "/m.jpg", gallery: ["/m.jpg", "/g.jpg"] } } }).promise;
}).then(function (imgs) {
  eq("重复去重", imgs, ["/m.jpg", "/g.jpg"]);

  // 8. 顶层 image 兜底(列表 summary 形态, 无 images 嵌套)
  return runLoadGal({ product: { image: "/top.jpg" } }).promise;
}).then(function (imgs) {
  eq("image 兜底", imgs, ["/top.jpg"]);

  // 9. fetch 失败 -> 空数组(单图详情不渲染缩略条的前置)
  return runLoadGal("REJECT").promise;
}).then(function (imgs) {
  eq("失败兜底空数组", imgs, []);

  // 10. 结果缓存(GAL 命中不再二次 fetch)
  var r2 = runLoadGal({ product: { images: { main: "/x.jpg", gallery: [] } } });
  return r2.promise.then(function () { return r2.promise; }).then(function () {
    eq("缓存命中不重复请求", r2.fetchCalls.length, 1);
  });
}).then(function () {
  console.log("pass=" + pass + " fail=" + fail);
  process.exit(fail ? 1 : 0);
}).catch(function (e) {
  console.error("TEST CRASH:", e);
  process.exit(1);
});
