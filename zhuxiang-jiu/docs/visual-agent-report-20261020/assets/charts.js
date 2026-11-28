// 图形分析 Agent 体系总结报告 — 图表脚本(ECharts + Mermaid 初始化在页内)
(function () {
  var style = getComputedStyle(document.documentElement);
  var accent = style.getPropertyValue('--accent').trim();
  var accent2 = style.getPropertyValue('--accent2').trim();
  var ink = style.getPropertyValue('--ink').trim();
  var muted = style.getPropertyValue('--muted').trim();
  var rule = style.getPropertyValue('--rule').trim();
  var bg2 = style.getPropertyValue('--bg2').trim();

  // --- Chart 1: 交付里程碑(全量测试 / 知识库三元组) ---
  var el1 = document.getElementById('chart-milestones');
  if (el1) {
    var c1 = echarts.init(el1, null, { renderer: 'svg' });
    c1.setOption({
      animation: false,
      tooltip: { trigger: 'axis', appendToBody: true },
      legend: { data: ['全量测试用例', '知识库三元组'],
                textStyle: { color: muted } },
      grid: { left: 48, right: 48, top: 44, bottom: 68 },
      xAxis: {
        type: 'category',
        data: ['基建基线', '主线P0', '主线P1', '主线P2', '质检P0',
               '质检P1', '质检P2', '词典闭环', '拍照识酒'],
        axisLabel: { color: muted, interval: 0, rotate: 32, fontSize: 11 },
        axisLine: { lineStyle: { color: rule } }
      },
      yAxis: [
        { type: 'value', name: '测试', axisLabel: { color: muted },
          splitLine: { lineStyle: { color: rule } },
          nameTextStyle: { color: muted } },
        { type: 'value', name: '三元组', axisLabel: { color: muted },
          splitLine: { show: false },
          nameTextStyle: { color: muted } }
      ],
      series: [
        { name: '全量测试用例', type: 'bar',
          data: [78, 106, 118, 132, 144, 152, 167, 173, 177],
          itemStyle: { color: accent }, barMaxWidth: 34 },
        { name: '知识库三元组', type: 'line', yAxisIndex: 1,
          data: [44, 47, 50, 53, 56, 61, 64, 68, 73],
          itemStyle: { color: accent2 }, lineStyle: { color: accent2 },
          symbolSize: 7 }
      ]
    });
    window.addEventListener('resize', function () { c1.resize(); });
  }

  // --- Chart 2: 真图实锤缺陷分类 ---
  var el2 = document.getElementById('chart-defects');
  if (el2) {
    var c2 = echarts.init(el2, null, { renderer: 'svg' });
    c2.setOption({
      animation: false,
      tooltip: { trigger: 'item', appendToBody: true },
      legend: { orient: 'vertical', right: 8, top: 'center',
                textStyle: { color: ink, fontSize: 12 } },
      grid: { left: 48, right: 140, top: 24, bottom: 32 },
      xAxis: { type: 'value', axisLabel: { color: muted },
               splitLine: { lineStyle: { color: rule } } },
      yAxis: {
        type: 'category',
        data: ['YAML 工程坑', '测试纪律', '统计陷阱', '契约/解析',
               '部署坑链', 'OCR 伪影/误读'],
        axisLabel: { color: ink, fontSize: 12 },
        axisLine: { lineStyle: { color: rule } }
      },
      series: [{
        type: 'bar',
        data: [
          { value: 2, itemStyle: { color: accent2 } },
          { value: 2, itemStyle: { color: accent2 } },
          { value: 2, itemStyle: { color: accent2 } },
          { value: 3, itemStyle: { color: accent } },
          { value: 4, itemStyle: { color: accent } },
          { value: 5, itemStyle: { color: accent } }
        ],
        barMaxWidth: 22,
        label: { show: true, position: 'right', color: muted,
                 formatter: '{c} 项' }
      }]
    });
    window.addEventListener('resize', function () { c2.resize(); });
  }

  // --- Chart 3: 指纹库与线上资产 ---
  var el3 = document.getElementById('chart-library');
  if (el3) {
    var c3 = echarts.init(el3, null, { renderer: 'svg' });
    c3.setOption({
      animation: false,
      tooltip: { trigger: 'item', appendToBody: true },
      legend: { bottom: 0, textStyle: { color: muted } },
      series: [{
        type: 'pie',
        radius: ['42%', '68%'],
        center: ['50%', '44%'],
        data: [
          { name: 'zz 系列(模板图)', value: 10, itemStyle: { color: accent2 } },
          { name: 'zx42 经典系列', value: 7, itemStyle: { color: accent } },
          { name: 'zx52 经典(实拍新增)', value: 4,
            itemStyle: { color: accent2 + '99' } }
        ],
        label: { color: ink, formatter: '{b}\n{c} 张' }
      }]
    });
    window.addEventListener('resize', function () { c3.resize(); });
  }
})();
