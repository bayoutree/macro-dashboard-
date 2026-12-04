/* [2026-12-04] 桩值/口径提示重构（主人指令 + CIO 复核）
 *
 * 改造要点：
 *   1. 顶部只留一行「异常信号」——数据不可用/断源必须可见，但不再逐条刷屏。
 *   2. 口径说明（这数怎么算的、源在哪）移到底部折叠区，默认收起。
 *   3. 佩雷斯阶段描述单列「主观判断」，不混进数据口径。
 *   4. 5 项无源桩值指标已下架（SUPPRESS），任何位置都不再展示。
 *
 * 铁律：异常可见，口径可折叠。不许把降级提示藏进折叠区。
 */
(function () {
  'use strict';

  var LABEL = {
    stub: '桩值（静态占位，非官方观测）',
    manual_compiled: '估算值（有公开来源、无历史序列）',
    rolling_single: '派生值（区间计算，非当期观测）',
    non_numeric: '主观判断（定性框架，非数值指标）',
    unverified: '未核实（来源待定级）',
    meta_error: '元数据待修（值有效、时间戳有误）',
    degraded: '数据降级（真值源断更）',
    offline: '数据待恢复（真值源断更）',
    lag_normal: '正常滞后'
  };

  // 已下架指标：无有效源头且不影响判断（2026-12-04 主人决定）
  var SUPPRESS = {
    'narrative_perez/indicators/vc_pe_funding': 1,
    'narrative_perez/indicators/ipo_count': 1,
    'constraint_debt_cycle/cn/structural_reform/proxy_indicators[3]': 1,
    'constraint_debt_cycle/cn/structural_reform/proxy_indicators[0]': 1,
    'constraint_rate_regime/forward_looking/indicators/breakeven_inflation/cn': 1
  };

  // 顶部必须可见的异常状态
  var ANOMALY = { stub: 1, unverified: 1, meta_error: 1, degraded: 1, offline: 1 };

  // 底部折叠区分组
  var GROUPS = [
    { key: 'unavailable', title: '一、数据不可用（桩值/无源）', statuses: ['stub', 'unverified', 'meta_error', 'degraded', 'offline'] },
    { key: 'derived', title: '二、派生值（由官方序列计算，非当期观测）', statuses: ['rolling_single'] },
    { key: 'estimated', title: '三、估算值（有公开来源、无历史序列，仅供参照）', statuses: ['manual_compiled'] },
    { key: 'subjective', title: '四、主观判断（定性框架，非数值指标）', statuses: ['non_numeric'] }
  ];

  function esc(s) {
    return String(s == null ? '' : s)
      .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');
  }

  function render(flags) {
    var list = (flags || []).filter(function (f) { return !SUPPRESS[f.path]; });
    if (!list.length) return;

    var anomalies = list.filter(function (f) { return ANOMALY[f.status]; });
    var main = document.querySelector('main') || document.body;

    // ---------- 顶部：一行异常信号 ----------
    if (anomalies.length) {
      var bar = document.createElement('div');
      bar.id = 'stub-notice';
      bar.setAttribute('role', 'alert');
      bar.style.cssText = [
        'margin:0 0 12px 0', 'padding:6px 12px',
        'background:rgba(120,53,15,.55)', 'border-left:3px solid #b45309',
        'border-radius:6px', 'color:#fde68a', 'font-size:12.5px', 'line-height:1.5'
      ].join(';');
      bar.innerHTML = '⚠ <b>' + anomalies.length + ' 项指标数据不可用</b>' +
        '（' + anomalies.map(function (f) { return esc(f.name); }).join('、') + '）' +
        '　<a href="#data-caliber" style="color:#fcd34d;text-decoration:underline" ' +
        'onclick="var d=document.getElementById(\'data-caliber\');if(d){d.open=true;}">口径说明</a>';
      main.insertBefore(bar, main.firstChild);
    }

    // ---------- 底部：折叠口径说明 ----------
    var sections = '';
    GROUPS.forEach(function (g) {
      var rows = list.filter(function (f) { return g.statuses.indexOf(f.status) >= 0; });
      if (!rows.length) return;
      sections += '<div style="margin:10px 0 0 0;font-weight:600;color:#cbd5e1">' + g.title + '</div><ul style="margin:4px 0 0 0;padding-left:18px">';
      rows.forEach(function (f) {
        var cur = (f.current !== undefined && f.current !== null)
          ? '，当前显示 ' + esc(f.current) + esc(f.unit || '') : '';
        var note = f.note ? '<br><span style="color:#94a3b8">' + esc(f.note) + '</span>' : '';
        sections += '<li style="margin:4px 0"><b>' + esc(f.name) + '</b>：' +
          esc(LABEL[f.status] || f.status || '未标注') + cur + note + '</li>';
      });
      sections += '</ul>';
    });

    var box = document.createElement('details');
    box.id = 'data-caliber';
    box.style.cssText = [
      'margin:28px 0 8px 0', 'padding:10px 14px', 'background:rgba(30,41,59,.55)',
      'border:1px solid #334155', 'border-radius:8px', 'color:#e2e8f0',
      'font-size:12.5px', 'line-height:1.65'
    ].join(';');
    box.innerHTML = '<summary style="cursor:pointer;color:#cbd5e1;font-weight:600">' +
      '数据口径说明（' + list.length + ' 项非官方观测值，点击展开）</summary>' +
      '<div style="margin-top:6px;color:#94a3b8">以下指标不是官方发布的当期观测值，' +
      '请勿按真实数据解读；已剔除无有效源头且不影响判断的指标。</div>' + sections;
    main.appendChild(box);
  }

  function boot() {
    fetch('data/v4_stub_flags.json?v=' + Date.now())
      .then(function (r) { return r.ok ? r.json() : null; })
      .then(function (d) {
        if (!d) return;
        render(d.flags || []);
      })
      .catch(function () { /* 静默：标识失败不能影响主看板 */ });
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', boot);
  } else {
    boot();
  }
})();
