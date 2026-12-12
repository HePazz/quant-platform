/* 量化平台前端：只读仓库里的数据文件；改自选股、手动触发才调 GitHub API。
 * 令牌（PAT）只存在本浏览器的 localStorage 里，除了发给 api.github.com
 * 不会去任何别处；页面本身不存、不发任何密钥。
 */
(function () {
  'use strict';

  var API = 'https://api.github.com';
  var LS_PAT = 'qp_pat';
  var LS_OWNER = 'qp_owner';
  var LS_REPO = 'qp_repo';
  // 刚在页面上保存过的自选股：数据文件只在定时运行后才更新，刷新后仍按
  // 保存的这份显示，避免看起来像没保存成功。等数据追上后自动作废。
  var LS_WATCHLIST = 'qp_saved_watchlist';
  var LS_WATCHLIST_NAMES = 'qp_saved_watchlist_names';

  /* 策略英文 key → 中文名（取自上游 AlphaSift strategies/README.md 的官方名称；
   * 新策略不在表里时回退显示原 key）。 */
  var STRATEGY_NAMES = {
    balanced_alpha: '均衡多因子',
    blue_chip_income: '蓝筹收益质量',
    capital_heat: '资金热度',
    dual_low: '双低选股',
    low_volatility_quality: '低波质量',
    momentum_quality: '趋势质量',
    oversold_reversal: '超跌反转',
    quality_value: '稳健价值',
    shrink_pullback: '缩量回踩',
    volume_breakout: '放量突破',
  };

  var state = {
    owner: localStorage.getItem(LS_OWNER) || 'HePazz',
    repo: localStorage.getItem(LS_REPO) || 'quant-platform',
    pat: localStorage.getItem(LS_PAT) || '',
    data: null,
    watchlist: [],
    watchlistNames: {},
  };

  function $(id) { return document.getElementById(id); }
  function esc(s) {
    return String(s == null ? '' : s).replace(/[&<>"']/g, function (c) {
      return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c];
    });
  }
  function showError(msg) {
    var b = $('error-banner');
    b.textContent = msg;
    b.hidden = !msg;
  }
  function setStatus(text) { $('data-status').textContent = text; }

  /* ---------------- 数据加载与渲染 ---------------- */

  function loadJson(url) {
    return fetch(url, { cache: 'no-store' }).then(function (r) {
      if (!r.ok) throw new Error('读数据失败：' + r.status + ' ' + url);
      return r.json();
    });
  }

  function loadLatest() {
    return loadJson('data/latest.json');
  }

  function render(data) {
    state.data = data;
    state.watchlist = (data.watchlist || []).slice();
    state.watchlistNames = data.watchlist_names || {};
    try {
      var saved = JSON.parse(localStorage.getItem(LS_WATCHLIST) || 'null');
      if (Array.isArray(saved) && saved.length && saved.every(function (c) { return /^\d{6}$/.test(c); })) {
        if (saved.join(',') === state.watchlist.join(',')) localStorage.removeItem(LS_WATCHLIST);
        else state.watchlist = saved;
      }
    } catch (e) { /* 本地记录坏了就按数据里的名单显示 */ }
    // 之前查到的名字先合并进来（数据里的优先），刷新后在数据追上之前也显示得出。
    try {
      var savedNames = JSON.parse(localStorage.getItem(LS_WATCHLIST_NAMES) || 'null');
      if (savedNames && typeof savedNames === 'object') {
        Object.keys(savedNames).forEach(function (c) {
          if (!state.watchlistNames[c] && typeof savedNames[c] === 'string') state.watchlistNames[c] = savedNames[c];
        });
      }
    } catch (e) {}
    $('sample-banner').hidden = !data.sample;
    var gen = data.generated_at ? new Date(data.generated_at) : null;
    // toLocaleString('zh-CN') 出来是 2026/11/29，和前面的 2026-11-29 混用，统一用 -。
    function fmtDT(d) {
      function p(n) { return (n < 10 ? '0' : '') + n; }
      return d.getFullYear() + '-' + p(d.getMonth() + 1) + '-' + p(d.getDate()) + ' ' +
        p(d.getHours()) + ':' + p(d.getMinutes()) + ':' + p(d.getSeconds());
    }
    setStatus(
      (data.trade_date ? data.trade_date + ' ' : '') +
      (gen ? '更新于 ' + fmtDT(gen) : '暂无数据')
    );
    renderPicks(data.picks);
    renderAuction(data.auction);
    renderReports(data.reports, data.reports_date || data.trade_date);
    loadScoreHistory();
    renderIntraday(data.intraday);
    renderTrack(data.track_record);
    renderMarket(data.market);
    renderPosition(data.position, data.risk);
    renderBacktest(data.backtest, data.factors, data.walkforward);
    renderHealth(data.health);
    renderHrp(data.hrp);
    renderWatchlist();
    resolveWatchlistNames();
    renderOverview(data);
  }

  // 总览页：先给结论，再给关键数字。标签页布局的第一屏，早上扫一眼就够。
  function renderOverview(data) {
    var auction = data.auction || {};
    // 开盘复核的数组叫 picks（不是 items），结论在 verdict 字段；
    // 指数涨跌在 market_regime.index_change_pct 里。
    var items = auction.picks || [];
    function isGood(x) { return x.verdict && x.verdict.indexOf('值得入') >= 0; }
    function isWeak(x) { return x.verdict && x.verdict.indexOf('跳空') >= 0; }
    var good = items.filter(isGood).length;
    var weak = items.filter(isWeak).length;
    var idxChg = (auction.market_regime || {}).index_change_pct;
    var reports = data.reports || {};
    var codes = Object.keys(reports);
    var market = data.market || {};
    // 结论卡
    var concl = $('overview-conclusion');
    if (items.length) {
      concl.innerHTML = '<div class="conclusion"><div class="big">今日结论：' + good + ' 只值得入 · ' + weak + ' 只跳空走弱</div>'
        + '<div class="muted">开盘复核 ' + esc(auction.date || '') + ' · 上证指数开盘 ' + fmtPct(idxChg)
        + ' · 选股 ' + esc((data.picks || {}).trade_date || '') + '</div></div>';
    } else {
      concl.innerHTML = '<div class="conclusion"><div class="big">今日结论：暂无开盘复核</div>'
        + '<div class="muted">开盘复核在交易日 09:21 跑，约 09:23 出结果。</div></div>';
    }
    // 市场状态行（market_regime.py 定性：平稳/震荡/紧张/暴跌 + 刹车倍数）；
    // 没有 regime 数据（旧数据/还没跑）就不显示，页面与旧版一致。
    var regimeBox = $('overview-regime');
    if (regimeBox) {
      var regime = data.regime;
      if (regime && regime.label) {
        regimeBox.innerHTML = '<div class="regime-line regime-' + esc(regime.state || '') + '">'
          + '<b>市场状态：' + esc(regime.label) + '</b>'
          + (regime.brake_factor != null ? ' · 刹车×' + esc(regime.brake_factor) : '')
          + (regime.reason ? ' · ' + esc(regime.reason) : '')
          + (regime.date ? ' <span class="muted">（' + esc(regime.date) + '）</span>' : '')
          + '</div>';
      } else {
        regimeBox.innerHTML = '';
      }
    }
    // KPI
    $('overview-kpis').innerHTML =
      '<div class="kpi"><div class="num up">' + good + '</div><div class="lbl">值得入（只）</div></div>'
      + '<div class="kpi"><div class="num">' + weak + '</div><div class="lbl">跳空走弱（只）</div></div>'
      + '<div class="kpi"><div class="num">' + codes.length + '</div><div class="lbl">自选股（只）</div></div>'
      + '<div class="kpi"><div class="num">' + esc((data.picks || {}).trade_date || '—') + '</div><div class="lbl">选股日期</div></div>';
    // 自选股评分
    $('overview-reports').innerHTML = codes.length
      ? '<table><thead><tr><th>代码</th><th>名称</th><th>评分</th><th>建议</th></tr></thead><tbody>'
        + codes.map(function (c) {
            var r = reports[c];
            return '<tr><td>' + esc(c) + '</td><td>' + esc(r.name || '') + '</td><td><b>' + esc(r.score) + '</b></td><td>' + esc(r.advice || '') + '</td></tr>';
          }).join('') + '</tbody></table>'
      : '<p class="muted">暂无研报。</p>';
    // 大盘一句话：只取复盘的第一段结论（到第一个"一、"小节为止），去掉复盘自己的标题行；
    // 太长才截断，断在句号处，不能把数字拦腰截断（之前 slice(0,220) 把"4551家"截成"45…"）。
    var review = (market.review || '暂无').split('\n一、')[0]
      .replace(/^🎯\s*大盘复盘\s*\n?/, '')
      .replace(/^\d{4}-\d{2}-\d{2}\s*大盘复盘[^\n]*\n?/, '')
      .replace(/\n/g, ' ').replace(/\s+/g, ' ').trim();
    if (review.length > 220) {
      var cutAt = review.lastIndexOf('。', 220);
      review = cutAt > 80 ? review.slice(0, cutAt + 1) : review.slice(0, 220) + '…';
    }
    $('overview-market').innerHTML = '<p class="muted">'
      + (market.data_missing ? '今日涨跌家数、成交额数据缺失，大盘复盘为模板生成，结论仅供参考。' : '')
      + esc(review) + '</p>';
    // 选股标签上的跳空走弱角标
    var badge = $('tab-badge-picks');
    if (badge) {
      if (weak > 0) { badge.textContent = weak; badge.hidden = false; }
      else badge.hidden = true;
    }
  }

  function fmtPct(v) {
    if (v == null || isNaN(v)) return '—';
    return (v > 0 ? '+' : '') + Number(v).toFixed(2) + '%';
  }

  // 刹车横幅：市场状态倍数小于 1 时才显示（震荡×0.8 / 紧张×0.5 /
  // 暴跌×0）。竞价段自带 note 文案；仓位段只有倍数，文案在这里拼。
  function brakeBanner(brake) {
    if (!brake || brake.factor == null || brake.factor >= 1) return '';
    var text = brake.note || (brake.factor === 0
      ? '市场' + (brake.label || '') + '，刹车×0：今日不开新仓，建议仓位已归零。'
      : '市场' + (brake.label || '') + '，刹车×' + brake.factor + '：建议仓位已按倍数下调。');
    return '<div class="brake-banner brake-' + esc(brake.state || '') + '">' + esc(text) + '</div>';
  }

  // AI 理由里的英文是上游策略键名和指标缩写，W-Tao 看不懂英文，页面上
  // 翻成中文（只改显示，不改存的数据）：screen=规则筛选、reversal=超跌
  // 反转、momentum=趋势质量、RSI=相对强弱指标、PE=市盈率、PB=市净率、
  // MA<n>=<n>日均线。没见过的英文原样保留。
  var EN_CN = [['screen', '规则筛选'], ['reversal', '超跌反转'], ['momentum', '趋势质量'],
    ['RSI', '相对强弱指标'], ['PE', '市盈率'], ['PB', '市净率'],
    ['risk-on', '风险偏好'], ['beta', '贝塔']];
  function translateEn(text) {
    var out = text || '';
    EN_CN.forEach(function (pair) { out = out.split(pair[0]).join(pair[1]); });
    out = out.replace(/MA(\d+)/g, '$1日均线');
    // 概念领跌榜里常混进正涨幅的（上游 DSA 排名标错，4/5 是涨的），
    // 叫“领跌”会误导人，改叫“涨幅最小”才诚实。行业领跌榜全是负的，是对的，不改。
    // 放在 “ Top N → 前 N 名” 之前，不然 “领跌 Top 5” 会先变成 “领跌前 5 名”。
    out = out.replace(/概念板块领跌 Top 5/g, '概念板块涨幅最小前 5 名');
    // 大盘复盘里的 “行业板块领涨 Top 5” → “行业板块领涨前 5 名”。
    out = out.replace(/ Top (\d+)/g, '前 $1 名');
    return out;
  }

  function renderPicks(picks) {
    $('picks-date').textContent = picks && picks.trade_date ? '· ' + picks.trade_date : '';
    // 选股日期比研报日期旧时说明一句（比如周末：选股停在上周五）。
    var dateNote = $('picks-date-note');
    if (picks && picks.trade_date && state.data && state.data.trade_date
        && picks.trade_date !== state.data.trade_date) {
      dateNote.textContent = '选股为 ' + picks.trade_date + '（最近交易日）；周末无交易，选股停在上周五。';
      dateNote.hidden = false;
    } else if (dateNote) {
      dateNote.hidden = true;
    }
    var brief = $('ai-brief');
    var srcLabel = $('ai-brief-source');
    if (picks && picks.ai_brief) {
      // AI 复核的 ai_brief 是对象（{mode, headline, ...}），规则版是字符串。
      var briefText = typeof picks.ai_brief === 'string' ? picks.ai_brief
        : (picks.ai_brief.headline || picks.ai_brief.regime_interpretation || '');
      brief.textContent = translateEn(briefText);
      brief.hidden = !briefText;
      // 简报是 AI 的观点（DeepSeek），和下面 DSA 的大盘复盘是两个来源、
      // 两种口径，标出来，免得两处结论看着像一个人说的。
      if (srcLabel) {
        if (typeof picks.ai_brief === 'object' && picks.ai_brief.mode === 'llm') {
          srcLabel.textContent = 'AI 复核观点' + (picks.ai_brief.model ? '（' + picks.ai_brief.model + '）' : '') + '：';
          srcLabel.hidden = false;
        } else {
          srcLabel.hidden = true;
        }
      }
    } else {
      brief.hidden = true;
      if (srcLabel) srcLabel.hidden = true;
    }
    // 挑刺者复核（skeptic_review.py 对抗复核共识股）：status=ok 才显示，
    // 失败/缺失时整块隐藏，选股页与旧版一致。
    var skBox = $('skeptic-box');
    if (skBox) {
      var sk = picks && picks.skeptic;
      if (sk && sk.status === 'ok' && ((sk.items || []).length || sk.overall)) {
        var skNames = {};
        ((picks && picks.strategies) || []).forEach(function (s) {
          (s.picks || []).forEach(function (p) {
            if (p.code && p.name && !skNames[p.code]) skNames[p.code] = p.name;
          });
        });
        skBox.innerHTML = '<div class="skeptic"><h3>挑刺者复核'
          + (sk.model ? ' <span class="muted">（' + esc(sk.model) + '）</span>' : '') + '</h3>'
          + (sk.overall ? '<p>' + esc(translateEn(sk.overall)) + '</p>' : '')
          + (sk.items || []).map(function (it) {
              return '<div class="report"><h3>' + esc(it.code) + ' ' + esc(skNames[it.code] || '') + '</h3>'
                + (it.attack ? '<p><b>反驳：</b>' + esc(translateEn(it.attack)) + '</p>' : '')
                + (it.invalidator ? '<p><b>证伪条件：</b>' + esc(translateEn(it.invalidator)) + '</p>' : '')
                + '</div>';
            }).join('')
          + '</div>';
        skBox.hidden = false;
      } else {
        skBox.innerHTML = '';
        skBox.hidden = true;
      }
    }
    var box = $('picks-list');
    var strategies = (picks && picks.strategies) || [];
    // 哪些策略有 AI 复核表：规则表有、AI 表没有的要说明一句，否则看起
    // 来像漏了（低波质量、放量突破本次就没有 AI 复核）。
    var aiStrategies = {};
    strategies.forEach(function (s) { if (s.source === 'ai') aiStrategies[s.strategy] = true; });
    if (!strategies.length) {
      box.innerHTML = '<p class="muted">暂无选股数据（等今天 18:30 的选股任务跑完）。</p>';
    } else {
      box.innerHTML = strategies.map(function (s) {
        var rows = (s.picks || []).map(function (p) {
          // 上游 AI 的风险等级是英文 low / medium / high，页面上翻成中文；
          // 规则版已经是中文（低/中/中高/高），原样显示。
          var riskCn = { low: '低', medium: '中', high: '高' }[p.risk_level] || p.risk_level || '';
          return '<tr><td>' + esc(p.rank) + '</td><td><b>' + esc(p.code) + '</b><br>' +
            esc(p.name) + '</td><td>' + esc(p.final_score) + '</td><td>' + esc(p.industry || '') +
            '</td><td>' + esc(riskCn) + '</td><td>' + esc(translateEn(p.ranking_reason || '')) + '</td></tr>';
        }).join('');
        // 同一策略有两张表：规则筛选和 AI 复核，标题中文名相同、分数不同。
        // 来源是 merge 时写的 source 字段（"ai" / "rules"）；老数据没有这
        // 个字段时不猜、不标，只显示策略名。
        var label = s.source === 'ai' ? 'AI 复核' : s.source === 'rules' ? '规则筛选' : '';
        var head = '<h3>' + esc(STRATEGY_NAMES[s.strategy] || s.strategy) +
          (label ? ' · ' + label : '') + '（' + (s.picks || []).length + ' 只）</h3>';
        // 0 只入选时不画空表，写一句说明。
        if (!(s.picks || []).length) return head + '<p class="muted">今日无入选。</p>';
        var tail = '';
        // 规则表有、AI 表没有：说明一句，不是漏了（本次 AI 只复核了部分策略）。
        if (s.source === 'rules' && !aiStrategies[s.strategy]) {
          tail = '<p class="muted">本次无 AI 复核。</p>';
        }
        return head +
          '<table><thead><tr><th>#</th><th>代码 / 名称</th><th>得分</th><th>行业</th><th>风险</th><th>入选理由</th></tr></thead><tbody>' +
          rows + '</tbody></table>' + tail;
      }).join('');
    }
    // announcement_risks 可能是数组（旧格式），也可能是对象
    // {checked_count, flagged_count, by_code: {code: {name, announcement_summary, ...}}}（AI 报告格式）。
    var risksRaw = (picks && picks.announcement_risks) || [];
    var risks = Array.isArray(risksRaw) ? risksRaw
      : (risksRaw.by_code ? Object.keys(risksRaw.by_code).map(function (code) {
          var it = risksRaw.by_code[code] || {};
          var sum = (it.announcement_summary || '').split('|')[0].trim();
          return (it.code || code) + ' ' + (it.name || '') + (sum ? '：' + sum : '');
        }) : []);
    $('announcement-risks').hidden = !risks.length;
    $('risks-list').innerHTML = risks.map(function (r) {
      return '<li>' + esc(typeof r === 'string' ? r : (r.text || r.title || JSON.stringify(r))) + '</li>';
    }).join('');
    if (picks && picks.stale) {
      $('picks-note').textContent = '注意：数据包是旧的（' + esc(picks.stale_reason || 'stale') + '），今天的结果可能不全。';
    }
  }

  function renderAuction(auction) {
    $('auction-date').textContent = auction && auction.date ? '· ' + auction.date : '';
    var box = $('auction-box');
    if (!auction) {
      box.innerHTML = '<p class="muted">暂无竞价复核（交易日 09:21 才跑）。</p>';
      return;
    }
    if (auction.market_open === false) {
      // market_open=false 有两种可能：真休市，或开盘前误跑写出的空记录
      // （2026-12-02 凌晨 01:27 那条）。生成时间早于当天 09:21 的不算休市。
      var genAt = auction.generated_at ? new Date(auction.generated_at) : null;
      var openAt = auction.date ? new Date(auction.date + 'T09:21:00+08:00') : null;
      if (genAt && openAt && genAt < openAt) {
        box.innerHTML = '<p class="muted">暂无竞价复核（今日 09:21 才跑）。</p>';
      } else {
        box.innerHTML = '<p class="muted">今日休市，无竞价复核。</p>';
      }
      return;
    }
    var html = '';
    if (auction.note) html += '<p class="brief">' + esc(auction.note) + '</p>';
    if (auction.summary) html += '<p>' + esc(auction.summary) + '</p>';
    if (auction.market_regime && auction.market_regime.note) {
      html += '<p class="muted">' + esc(auction.market_regime.note) + '</p>';
    }
    html += brakeBanner(auction.brake);
    var picks = auction.picks || [];
    if (!picks.length) {
      html += '<p class="muted">今日无竞价复核数据。</p>';
    } else {
      html += picks.map(function (p) {
        // 得分是昨晚选股的综合得分（final_score），放标题上，复核时一眼看得出这只股昨晚排第几档。
        var score = (p.final_score != null && isFinite(p.final_score))
          ? ' <span class="score">得分 ' + Number(p.final_score).toFixed(2) + '</span>' : '';
        return '<div class="report"><h3>' + esc(p.code) + ' ' + esc(p.name || '') + score + '</h3>' +
          (p.verdict ? '<p><b>结论：</b>' + esc(p.verdict) + '</p>' : '') +
          (p.reason ? '<p>' + esc(p.reason) + '</p>' : '') + '</div>';
      }).join('');
    }
    box.innerHTML = html;
  }

  function renderIntraday(intraday) {
    $('intraday-date').textContent = intraday && intraday.date ? '· ' + intraday.date : '';
    var box = $('intraday-box');
    if (!intraday) {
      box.innerHTML = '<p class="muted">暂无尾盘提醒（交易日 14:30 才跑）。</p>';
      return;
    }
    if (intraday.market_open === false) {
      // 同竞价区：生成时间早于当天 14:30 的不算休市，是开盘前误跑的空记录。
      var genAt = intraday.generated_at ? new Date(intraday.generated_at) : null;
      var openAt = intraday.date ? new Date(intraday.date + 'T14:30:00+08:00') : null;
      if (genAt && openAt && genAt < openAt) {
        box.innerHTML = '<p class="muted">暂无尾盘提醒（今日 14:30 才跑）。</p>';
      } else {
        box.innerHTML = '<p class="muted">今日休市，无尾盘检查。</p>';
      }
      return;
    }
    var html = '';
    if (intraday.summary) html += '<p>' + esc(intraday.summary) + '</p>';
    var stocks = intraday.stocks || [];
    if (!stocks.length) {
      html += '<p class="muted">今日无尾盘检查数据。</p>';
    } else {
      html += stocks.map(function (s) {
        var flags = (s.flags || []).length
          ? ' <span class="score">' + esc(s.flags.join('、')) + '</span>' : '';
        return '<div class="report"><h3>' + esc(s.code) + ' ' + esc(s.name || '') + flags + '</h3>' +
          (s.reminder ? '<p>' + esc(s.reminder) + '</p>' : '') + '</div>';
      }).join('');
    }
    box.innerHTML = html;
  }

  function renderReports(reports, tradeDate) {
    $('reports-date').textContent = tradeDate ? '· ' + tradeDate : '';
    // 研报日期比当天旧时说明一句（比如分析失败的晚上，看到的是旧研报）。
    var dateNote = $('reports-date-note');
    if (dateNote) {
      if (tradeDate && state.data && state.data.trade_date
          && tradeDate !== state.data.trade_date) {
        dateNote.textContent = '研报为 ' + tradeDate + '（最近交易日）。';
        dateNote.hidden = false;
      } else {
        dateNote.hidden = true;
      }
    }
    var box = $('reports-list');
    var codes = Object.keys(reports || {});
    // 卡片按自选股顺序排，别按数据字典的顺序乱排；不在自选股里的排最后。
    var order = {};
    state.watchlist.forEach(function (c, i) { order[c] = i; });
    codes.sort(function (a, b) {
      var x = order[a], y = order[b];
      if (x == null && y == null) return a < b ? -1 : 1;
      if (x == null) return 1;
      if (y == null) return -1;
      return x - y;
    });
    if (!codes.length) {
      box.innerHTML = '<p class="muted">暂无研报（等今天 18:00 的分析任务跑完）。</p>';
      return;
    }
    box.innerHTML = codes.map(function (code) {
      var r = reports[code] || {};
      var link = r.html ? ' <a href="' + esc(r.html) + '" target="_blank" rel="noopener">看完整报告</a>' : '';
      return '<div class="report"><h3>' + esc(code) + ' ' + esc(r.name || '') +
        (r.score != null ? ' <span class="score">评分 ' + esc(r.score) + '</span>' : '') + '</h3>' +
        (r.advice ? '<p><b>建议：</b>' + esc(r.advice) + '</p>' : '') +
        (r.summary ? '<p>' + esc(translateEn(r.summary || '')) + '</p>' : '') + link + '</div>';
    }).join('');
  }

  var SCORE_COLORS = ['#0b5fff', '#1a9e54', '#e07b00', '#d62728', '#9467bd', '#8c564b', '#e377c2', '#17becf'];

  /* 评分日变化 + 评分走势：读 data/history.json 里的日期表，再读每天的
   * data/days/<日期>.json（最近 30 天），从各天研报的 score 连出来。
   * 不依赖最新那天的接口，和当前看哪一天无关。 */
  // 周末/节假日没跑分析时，当天的快照和上一天完全相同（顺延）。
  // “今天”取最近一次评分真正变了的那天，走势图也不画顺延的假点。
  function effectiveDays(days) {
    function same(a, b) {
      var codes = state.watchlist.slice();
      for (var i = 0; i < codes.length; i++) {
        var c = codes[i];
        var x = a.reports[c] && a.reports[c].score;
        var y = b.reports[c] && b.reports[c].score;
        if (x !== y) return false;
      }
      return true;
    }
    var out = days.slice();
    while (out.length >= 2 && same(out[out.length - 1], out[out.length - 2])) out.pop();
    return out;
  }

  function loadScoreHistory() {
    var changeBox = $('score-change-box');
    var trendBox = $('score-trend-box');
    if (!changeBox || !trendBox) return;
    changeBox.innerHTML = '<p class="muted">加载中…</p>';
    trendBox.innerHTML = '<p class="muted">加载中…</p>';
    // 8 秒还没回来就当加载失败，写清楚，别一直“加载中…”。
    var done = false;
    var timer = setTimeout(function () {
      if (done) return;
      changeBox.innerHTML = '<p class="muted">历史评分加载超时，请刷新重试。</p>';
      trendBox.innerHTML = '<p class="muted">历史评分加载超时，请刷新重试。</p>';
    }, 8000);
    loadJson('data/history.json').then(function (h) {
      var dates = (h.dates || []).slice().sort();
      if (!dates.length) throw new Error('no dates');
      var useDates = dates.slice(-30);
      return Promise.all(useDates.map(function (d) {
        return loadJson('data/days/' + d + '.json').then(function (j) {
          return { date: d, reports: j.reports || {} };
        }).catch(function () { return null; });
      })).then(function (days) {
        days = days.filter(function (x) { return x; });
        if (!days.length) throw new Error('no days');
        days = effectiveDays(days);
        done = true; clearTimeout(timer);
        renderScoreChange(days);
        renderScoreTrend(days);
      });
    }).catch(function () {
      done = true; clearTimeout(timer);
      changeBox.innerHTML = '<p class="muted">暂无历史评分。</p>';
      trendBox.innerHTML = '<p class="muted">暂无历史评分。</p>';
    });
  }

  function renderScoreChange(days) {
    var box = $('score-change-box');
    var today = days[days.length - 1];
    if (!today) { box.innerHTML = '<p class="muted">暂无历史评分。</p>'; return; }
    // 往前找最近一次评分有变化的那天（周末没跑分析时快照相同，跳过它）。
    var prev = null;
    for (var i = days.length - 2; i >= 0; i--) {
      var diff = false;
      var keys = Object.keys(today.reports);
      for (var k = 0; k < keys.length; k++) {
        var c = keys[k];
        var a = today.reports[c] && today.reports[c].score;
        var b = days[i].reports[c] && days[i].reports[c].score;
        if (a != null && a !== b) { diff = true; break; }
      }
      if (diff) { prev = days[i]; break; }
    }
    if (!prev) prev = days.length >= 2 ? days[days.length - 2] : null;
    var rows = state.watchlist.map(function (code) {
      var r = today.reports[code];
      if (!r || r.score == null) return null;
      var p = prev && prev.reports[code];
      return {
        code: code,
        name: state.watchlistNames[code] || r.name || '',
        today: r.score,
        prev: p ? p.score : null,
      };
    }).filter(function (x) { return x; });
    if (!rows.length) {
      box.innerHTML = '<p class="muted">暂无评分（等今天 18:07 的分析任务跑完）。</p>';
      return;
    }
    var head = '<p class="muted">对比 ' + esc(today.date) + ' 与 ' + esc(prev ? prev.date : '—') +
      ' 的研报评分：涨了还是跌了几分。</p>';
    box.innerHTML = head + '<table><thead><tr><th>股票</th><th>' + esc(today.date.slice(5)) + '</th><th>' +
      esc(prev ? prev.date.slice(5) : '—') + '</th><th>变化</th></tr></thead><tbody>' +
      rows.map(function (r) {
        var delta = r.prev == null ? null : r.today - r.prev;
        var cell = delta == null ? '<span class="muted">新加</span>'
          : delta > 0 ? '<span class="delta-up">▲+' + delta + '</span>'
          : delta < 0 ? '<span class="delta-down">▼' + delta + '</span>'
          : '<span class="delta-flat">±0</span>';
        return '<tr><td>' + esc(r.code) + ' ' + esc(r.name) + '</td><td>' + esc(r.today) + '</td><td>' +
          (r.prev == null ? '—' : esc(r.prev)) + '</td><td>' + cell + '</td></tr>';
      }).join('') + '</tbody></table>';
  }

  function renderScoreTrend(days) {
    var box = $('score-trend-box');
    var codes = state.watchlist.slice();
    if (!codes.length) { box.innerHTML = '<p class="muted">暂无自选股。</p>'; return; }
    var series = {};
    codes.forEach(function (code) { series[code] = []; });
    days.forEach(function (d) {
      codes.forEach(function (code) {
        var r = d.reports[code];
        if (r && r.score != null) series[code].push({ date: d.date, score: r.score });
      });
    });
    var drawable = codes.filter(function (c) { return series[c].length >= 2; });
    var single = codes.filter(function (c) { return series[c].length === 1; });
    if (!drawable.length) {
      box.innerHTML = '<p class="muted">暂无走势：每只股至少要有 2 天评分才连得成线。' +
        (single.length ? '只有 1 天评分：' + single.map(function (c) { return esc(c); }).join('、') + '。' : '') + '</p>';
      return;
    }
    var all = [];
    drawable.forEach(function (c) { series[c].forEach(function (p) { all.push(p.score); }); });
    // Y 轴取 10 的整倍数，刻度均匀（20、30、40……），别出 24、32、41 这种数。
    var lo = Math.max(0, Math.floor((Math.min.apply(null, all) - 5) / 10) * 10);
    var hi = Math.min(100, Math.ceil((Math.max.apply(null, all) + 5) / 10) * 10);
    var W = 340, H = 200, PL = 34, PR = 10, PT = 14, PB = 22;
    var dates = days.map(function (d) { return d.date; });
    var n = dates.length;
    function X(i) { return PL + (n <= 1 ? 0 : i * (W - PL - PR) / (n - 1)); }
    function Y(s) { return PT + (hi - s) * (H - PT - PB) / (hi - lo); }
    function shortDate(d) { return d.slice(5); }
    var step = Math.max(1, Math.ceil(n / 8));
    var svg = '';
    var ticks = 4;
    for (var t = 0; t <= ticks; t++) {
      var v = lo + (hi - lo) * t / ticks;
      var y = Y(v);
      svg += '<line x1="' + PL + '" y1="' + y.toFixed(1) + '" x2="' + (W - PR) + '" y2="' + y.toFixed(1) +
        '" stroke="var(--border)" stroke-width="1"' + (t > 0 && t < ticks ? ' stroke-dasharray="3 3"' : '') + '/>' +
        '<text x="' + (PL - 5) + '" y="' + (y + 3).toFixed(1) + '" font-size="10" fill="var(--muted)" text-anchor="end">' + Math.round(v) + '</text>';
    }
    dates.forEach(function (d, i) {
      if (i % step !== 0 && i !== n - 1) return;
      // 首尾两个标签分别左对齐 / 右对齐，否则 "11-29" 会被卡片右缘切掉一半。
      var anchor = i === 0 ? 'start' : (i === n - 1 ? 'end' : 'middle');
      svg += '<text x="' + X(i).toFixed(1) + '" y="' + (H - 6) + '" font-size="10" fill="var(--muted)" text-anchor="' + anchor + '">' + esc(shortDate(d)) + '</text>';
    });
    drawable.forEach(function (code, ci) {
      var color = SCORE_COLORS[ci % SCORE_COLORS.length];
      var pts = series[code];
      var idx = {};
      days.forEach(function (d, i) { idx[d.date] = i; });
      var line = pts.map(function (p) { return X(idx[p.date]).toFixed(1) + ',' + Y(p.score).toFixed(1); }).join(' ');
      svg += '<polyline points="' + line + '" fill="none" stroke="' + color + '" stroke-width="2"/>';
      pts.forEach(function (p, pi) {
        // 只标每条线最后一个点（当天的值）：全标的话分数挨得近的
        // （比如 48 和 46、37 和 35）在同一个 x 上会压在一起。
        // 最后一个点的标签右对齐，避免被卡片右缘切掉。
        var showLabel = pi === pts.length - 1;
        var labelAnchor = idx[p.date] === n - 1 ? 'end' : 'middle';
        svg += '<circle cx="' + X(idx[p.date]).toFixed(1) + '" cy="' + Y(p.score).toFixed(1) + '" r="3" fill="' + color + '"/>';
        if (showLabel) {
          svg += '<text x="' + X(idx[p.date]).toFixed(1) + '" y="' + (Y(p.score) - 7).toFixed(1) +
            '" font-size="10" font-weight="700" fill="' + color + '" text-anchor="' + labelAnchor + '">' + p.score + '</text>';
        }
      });
    });
    var legend = drawable.map(function (code, ci) {
      var color = SCORE_COLORS[ci % SCORE_COLORS.length];
      return '<span style="color:' + color + ';">●</span> ' + esc(code) + ' ' + esc(state.watchlistNames[code] || '');
    }).join(' &nbsp; ');
    var note = single.length ? '<p class="muted">只有 1 天评分、暂无走势：' + single.map(function (c) { return esc(c); }).join('、') + '。</p>' : '';
    box.innerHTML = '<svg viewBox="0 0 ' + W + ' ' + H + '" style="width:100%;height:auto;display:block;">' + svg + '</svg>' +
      '<div style="font-size:13px;margin-top:4px;line-height:1.9;">' + legend + '</div>' + note;
  }

  function renderTrack(track) {
    var box = $('track-list');
    var stats = $('strategy-stats');
    if (!track || !track.history || !track.history.length) {
      box.innerHTML = '<p class="muted">还没有验收数据：选股跑过、且到 T+5 后才有数字。</p>';
      stats.innerHTML = '';
      return;
    }
    // track_comparison 是对象数组（上游口径），绝不能 JSON.stringify
    // 直接贴出来——之前就是这么贴的，页面上全是原始 JSON。
    function fmtPct(v) {
      if (v == null || isNaN(v)) return '—';
      return (v > 0 ? '+' : '') + Number(v).toFixed(1) + '%';
    }
    function windowCell(win) {
      if (!win) return '—';
      if (!win.sample_sufficient || (win.rules_excess_pct == null && win.ai_excess_pct == null)) {
        return '<span class="muted">待验收（样本不足）</span>';
      }
      var cell = '规则 ' + fmtPct(win.rules_excess_pct) + ' / AI ' + fmtPct(win.ai_excess_pct);
      if (win.paired_days) cell += '（' + win.paired_days + ' 天）';
      return cell;
    }
    box.innerHTML = track.history.filter(function (day) {
      // 跟踪只看交易日：周末（周六/周日）不开盘，不应出现验收标题。
      // 上游 history 里会混进周末日期（比如 11-28 周六、11-29 周日），显示出来
      // 和页脚“周六日不开盘”自相矛盾，这里直接过滤掉。
      var d = new Date(day.date + 'T12:00:00');
      var wd = d.getDay();
      return wd !== 0 && wd !== 6;
    }).slice(-10).reverse().map(function (day) {
      var comps = (day.track_comparison || []).filter(function (c) { return c && typeof c === 'object'; });
      if (!comps.length) return '<p><b>' + esc(day.date) + '</b> 待验收</p>';
      var rows = comps.map(function (c) {
        var wins = c.windows || {};
        return '<tr><td><b>' + esc(STRATEGY_NAMES[c.strategy] || c.strategy || '') + '</b></td>' +
          '<td>' + windowCell(wins['5']) + '</td>' +
          '<td>' + windowCell(wins['10']) + '</td>' +
          '<td>' + windowCell(wins['20']) + '</td></tr>';
      }).join('');
      return '<h3>' + esc(day.date) + '</h3>' +
        '<table><thead><tr><th>策略</th><th>T+5 超额</th><th>T+10 超额</th><th>T+20 超额</th></tr></thead><tbody>' +
        rows + '</tbody></table>';
    }).join('');
    var ss = track.strategy_stats || {};
    var names = Object.keys(ss);
    stats.innerHTML = names.length
      ? '<h3>各策略胜率 / 盈亏比（有已实现收益的才算）</h3>' + names.map(function (n) {
          var s = ss[n];
          return '<p>' + esc(n) + '：胜率 ' + esc(s.win_rate) + '，盈亏比 ' +
            esc(s.payoff_ratio == null ? '—' : s.payoff_ratio) + '（' + esc(s.observations) + ' 只）</p>';
        }).join('')
      : '';
  }

  function renderMarket(market) {
    var box = $('market-review');
    var review = (market && market.review) || '暂无';
    // 旧数据里复盘末尾可能挂一个空的附录标题（【结构化数据附录（系统解
    // 析用）】），后面没有任何内容，去掉它；新数据 extract 那边已经不写了。
    review = review.replace(/\n?【结构化数据附录（系统解析用）】\s*$/, '');
    // 复盘正文开头自带标题行（“🎯 大盘复盘 / 2026-11-30 大盘复盘 📈”），
    // 页面上已有“大盘复盘”二级标题，重复了，去掉（总览那边也去，做法一样）。
    review = review
      .replace(/^\s*🎯\s*大盘复盘\s*\n/, '')
      .replace(/^\d{4}-\d{2}-\d{2}\s*大盘复盘[^\n]*\n/, '');
    // 数据缺失时复盘是 DSA 模板生成的，结论照样下，读起来自相矛盾；
    // 原文不动，只在上面加一句提示。
    var note = (market && market.data_missing)
      ? '<p class="muted">今日涨跌家数、成交额数据缺失，大盘复盘为模板生成，结论仅供参考。</p>' : '';
    var html = esc(translateEn(review));
    // 复盘里的指数表是纯文本行（“指数 最新 涨跌幅 …”起头、接着 6 行
    // 指数），直接贴出来数字挤在一起。认出这几行，画成真正的表格；
    // 认不出来就原样贴（和原来一样），不报错。
    var lines = html.split('\n');
    for (var i = 0; i < lines.length; i++) {
      var t = lines[i].trim();
      if (t.indexOf('指数 最新 涨跌幅') !== 0) continue;
      var head = t.split(/\s+/);
      var rows = [];
      var j = i + 1;
      while (j < lines.length) {
        var m = lines[j].trim().match(/^(\S+)\s+([\d.]+)\s+(\S+)\s+([+-][\d.]+%)\s+([\d.]+)\s+([\d.]+)\s+([\d.]+)\s+([\d.]+%)\s+([\d.]+)$/);
        if (!m) break;
        rows.push(m.slice(1));
        j++;
      }
      if (!rows.length) break;
      var table = '<table><thead><tr>' + head.map(function (h) { return '<th>' + h + '</th>'; }).join('') + '</tr></thead><tbody>' +
        rows.map(function (r) {
          // 第 3 列是 🟢/🔴 + 涨跌幅，拼成一格。
          var cells = [r[0], r[1], r[2] + ' ' + r[3], r[4], r[5], r[6], r[7], r[8]];
          return '<tr>' + cells.map(function (c) { return '<td>' + c + '</td>'; }).join('') + '</tr>';
        }).join('') + '</tbody></table>';
      lines.splice(i, j - i, table);
      break;
    }
    box.innerHTML = note + lines.join('\n');
  }

  function renderPosition(position, risk) {
    var box = $('position-list');
    // 仓位标题用选股的日期（仓位就是按那天选股算的），不用仓位表自己的日期；
    // 仓位表是周日 11-29 生成的，标题写 11-29 会以为是按周日选股算的（周日不开盘）。
    var picksDate = state.data && state.data.picks && state.data.picks.trade_date;
    var titleDate = picksDate || (position && position.trade_date);
    $('position-date').textContent = titleDate ? '· ' + titleDate : '';
    var positions = (position && position.positions) || {};
    var codes = Object.keys(positions);
    // 仓位表本身只存代码，名字从当日选股里找；找不到的只显示代码
    var names = {};
    var strategies = ((state.data && state.data.picks) || {}).strategies || [];
    strategies.forEach(function (s) {
      (s.picks || []).forEach(function (p) {
        if (p.code && p.name && !names[p.code]) names[p.code] = p.name;
      });
    });
    // 仓位标题是仓位表的日期，选股可能比它旧（周末：仓位 11-29、选股 11-27），
    // 不说明口径会以为仓位是按今天选股算的。
    var basisNote = (picksDate && position && position.trade_date && picksDate !== position.trade_date)
      ? '<p class="muted">仓位按 ' + esc(picksDate) + ' 的选股算（最近交易日）。</p>' : '';
    box.innerHTML = brakeBanner(position && position.brake) + basisNote + (codes.length
      ? '<table><thead><tr><th>代码</th><th>建议仓位</th><th>止损</th><th>跟随止盈</th><th>依据</th></tr></thead><tbody>' +
        codes.map(function (code) {
          var p = positions[code];
          var label = names[code] ? code + ' ' + names[code] : code;
          return '<tr><td><b>' + esc(label) + '</b></td><td>' + esc(p.suggested_pct) + '%</td><td>-' +
            esc(p.stop_loss_pct) + '%</td><td>+' + esc(p.trailing_take_profit_pct) + '%</td><td>' +
            esc(p.note || p.source || '') + '</td></tr>';
        }).join('') + '</tbody></table>'
      : '<p class="muted">暂无仓位建议（等跟踪数据积累）。</p>');
    var checks = (risk && risk.account_checks) || [];
    $('risk-checks').innerHTML = checks.length
      ? '<h3>账户级风控线（自己对照券商 App）</h3><ul>' +
        checks.map(function (c) {
          return '<li>' + esc(c.line) + ' ' + esc(c.limit_pct) + '%：' + esc(c.action) + '</li>';
        }).join('') + '</ul>'
      : '';
  }

  /* 回测页：分组小卡片，别堆成一长串。
   * A 回测总览（原有口径不动） B 显著性 C quantstats 风险指标
   * D 月度收益（12 列，卡片内横滑） E 滚动前进验证；因子检验另起一段。 */
  function renderBacktest(backtest, factors, walkforward) {
    var box = $('backtest-box');
    function dash(v, suffix) {
      if (v == null) return '—';
      return esc(v) + (suffix || '');
    }
    function pct(v) {
      if (v == null) return '—';
      return (v > 0 ? '+' : '') + esc(v) + '%';
    }
    function bootstrapHtml(bs) {
      if (!bs) return '';
      var p = bs.p_win_rate_gt_50 == null ? '—' : (Math.round(bs.p_win_rate_gt_50 * 1000) / 10) + '%';
      var ci = (!bs.mean_ci_95 || bs.mean_ci_95[0] == null) ? '—' :
        '[' + esc(bs.mean_ci_95[0]) + '%, ' + esc(bs.mean_ci_95[1]) + '%]';
      return '<p>自助法（1000 次重抽样）：胜率高于 50% 的概率 ' + p + '，均值 95% 置信区间 ' + ci + '。</p>';
    }
    if (!backtest) {
      box.innerHTML = '<p class="muted">暂无回测。</p>';
    } else if (backtest.cumulative_net_pct == null && !backtest.horizons) {
      box.innerHTML = '<p><b>回测：</b>暂无结果。' + esc(backtest.note || '') + '</p>';
    } else {
      var html = '';
      // A. 回测总览（原有口径不动）
      html += '<div class="subcard"><h3>回测总览</h3><p>';
      if (backtest.cumulative_net_pct != null) {
        html += '累计净收益 ' + esc(backtest.cumulative_net_pct) + '%，最大回撤 ' +
          esc(backtest.max_drawdown_pct) + '%，夏普 ' + esc(backtest.sharpe) + '。';
      }
      html += esc(backtest.note || '') + '</p>';
      if (backtest.horizons) {
        html += '<div class="table-scroll"><table><tr><th>持有期</th><th>样本</th><th>平均净收益</th><th>胜率</th><th>累计净收益</th><th>最大回撤</th><th>夏普</th></tr>';
        [['t5', 'T+5'], ['t10', 'T+10'], ['t20', 'T+20']].forEach(function (pair) {
          var h = backtest.horizons[pair[0]];
          if (!h) return;
          html += '<tr><td>' + pair[1] + '</td><td>' + esc(h.n) + ' 只</td><td>' +
            dash(h.mean_net_pct, '%') + '</td><td>' + dash(h.win_rate_pct, '%') + '</td><td>' +
            dash(h.cumulative_net_pct, '%') + '</td><td>' + dash(h.max_drawdown_pct, '%') + '</td><td>' +
            dash(h.sharpe) + '</td></tr>';
        });
        html += '</table></div>';
        if (backtest.realized) {
          html += '<p class="muted small">已实现（提前卖出等不定持有期）：' +
            esc(backtest.realized.n) + ' 只，平均净收益 ' +
            esc(backtest.realized.mean_net_pct) + '%，胜率 ' +
            esc(backtest.realized.win_rate_pct) + '%。</p>';
        }
      }
      html += '</div>';
      // B. 显著性
      html += '<div class="subcard"><h3>显著性（t 值 · 95% 置信区间 · 所需样本）</h3>';
      var sigRows = '';
      [['t5', 'T+5'], ['t10', 'T+10'], ['t20', 'T+20']].forEach(function (pair) {
        var h = backtest.horizons && backtest.horizons[pair[0]];
        if (!h || !h.n) return;
        var ci = (h.ci95_lower_pct == null || h.ci95_upper_pct == null)
          ? '—' : '[' + esc(h.ci95_lower_pct) + '%, ' + esc(h.ci95_upper_pct) + '%]';
        sigRows += '<tr><td>' + pair[1] + '</td><td>' + esc(h.n) + ' 只</td><td>' +
          dash(h.t_stat) + '</td><td>' + ci + '</td><td>' +
          (h.n_needed == null ? '—' : esc(h.n_needed) + ' 只') + '</td></tr>';
      });
      if (sigRows) {
        html += '<div class="table-scroll"><table><tr><th>持有期</th><th>样本</th><th>t 值</th><th>95% 置信区间</th><th>还需样本</th></tr>' + sigRows + '</table></div>';
      } else {
        html += '<p class="muted">暂无显著性（样本不足）。</p>';
      }
      if (backtest.significance_note) {
        html += '<p class="muted small">' + esc(backtest.significance_note) + '</p>';
      }
      html += '</div>';
      // C. quantstats 风险指标
      html += '<div class="subcard"><h3>风险指标（quantstats）</h3>';
      var qs = backtest.quantstats;
      if (qs) {
        html += '<div class="table-scroll"><table><tr><th>Sortino</th><th>Calmar</th><th>VaR 95%</th><th>CVaR 95%（参数法）</th><th>CVaR 95%（历史法）</th><th>最长回撤</th></tr><tr><td>' +
          dash(qs.sortino) + '</td><td>' + dash(qs.calmar) + '</td><td>' + dash(qs.var_95_pct, '%') + '</td><td>' +
          dash(qs.cvar_95_pct, '%') + '</td><td>' + dash(qs.cvar_95_hist_pct, '%') + '</td><td>' +
          dash(qs.longest_drawdown_days, ' 天') + '</td></tr></table></div>';
      } else {
        html += '<p class="muted">暂无风险指标。' + esc(backtest.quantstats_note || '') + '</p>';
      }
      if (backtest.quantstats_note && qs) {
        html += '<p class="muted small">' + esc(backtest.quantstats_note) + '</p>';
      }
      html += '</div>';
      // D. 月度收益（12 列，卡片内横滑）
      html += '<div class="subcard"><h3>月度收益</h3>';
      var months = backtest.monthly_returns ? Object.keys(backtest.monthly_returns).sort() : [];
      if (months.length) {
        html += '<div class="table-scroll"><table><tr><th>月份</th>' +
          months.map(function (m) { return '<th>' + esc(m) + '</th>'; }).join('') + '</tr><tr><td>收益</td>' +
          months.map(function (m) {
            return '<td>' + pct(backtest.monthly_returns[m]) + '</td>';
          }).join('') + '</tr></table></div>' +
          '<p class="muted small">按结算日归属月份，缺月显示 —；净值只在到期结算日变动。</p>';
      } else {
        html += '<p class="muted">暂无月度收益。</p>';
      }
      html += '</div>';
      // E. 滚动前进验证
      html += '<div class="subcard"><h3>滚动前进验证</h3>';
      if (!walkforward) {
        html += '<p class="muted">暂无滚动前进验证（等 19:22 重建跑过）。</p>';
      } else if (!walkforward.windows || !walkforward.windows.length) {
        html += '<p class="muted">' + esc(walkforward.note || '样本不足，暂无滚动窗口。') + '</p>';
        html += bootstrapHtml(walkforward.bootstrap);
      } else {
        var wins = walkforward.windows;
        var show = wins.slice(-5);
        html += '<p>20 个交易日滚动窗口，共 ' + esc(wins.length) + ' 段（只显示最近 5 段）：</p>' +
          '<div class="table-scroll"><table><tr><th>窗口</th><th>样本</th><th>胜率</th><th>平均净收益</th></tr>' +
          show.map(function (w) {
            return '<tr><td>' + esc(w.start) + ' ~ ' + esc(w.end) + '</td><td>' + esc(w.n) + ' 只</td><td>' +
              dash(w.win_rate_pct, '%') + '</td><td>' + dash(w.mean_net_pct, '%') + '</td></tr>';
          }).join('') + '</table></div>';
        html += bootstrapHtml(walkforward.bootstrap);
        if (walkforward.note) html += '<p class="muted small">' + esc(walkforward.note) + '</p>';
      }
      html += '</div>';
      box.innerHTML = html;
    }
    var fhtml = '';
    if (!factors) {
      fhtml = '<p class="muted">暂无因子检验。</p>';
    } else {
      fhtml = '<p><b>因子检验：</b>' + (factors.ic == null
        ? '样本不足（' + esc(factors.observations) + ' 条）。' + esc(factors.note || '')
        : 'IC ' + esc(factors.ic) + '，ICIR ' + esc(factors.icir) + '，结论：' +
          esc(factors.verdict) + '。' + esc(factors.note || '')) + '</p>';
      if (factors.embargo_days != null) {
        fhtml += '<p class="muted small">已做 ' + esc(factors.embargo_days) + ' 日时间隔离：验证段 ' +
          esc(factors.validation_days) + ' 天（' + esc(factors.validation_observations) + ' 条），训练段 ' +
          esc(factors.train_days) + ' 天；训练段 IC ' + dash(factors.train_ic) + ' 仅作对照，结论以验证段为准。</p>';
      }
    }
    $('factors-box').innerHTML = fhtml;
  }

  /* 总览页顶栏健康横幅：平时只留一个小状态点，有问题才出横幅变色。
   * 老快照没有 health 段时不显示横幅也不显示状态点。 */
  function renderHealth(health) {
    var banner = $('health-banner');
    var dot = $('health-dot');
    if (!banner) return;
    if (!health) {
      banner.hidden = true;
      if (dot) dot.hidden = true;
      return;
    }
    var status = health.status || '未知';
    if (dot) {
      dot.hidden = false;
      dot.className = 'health-dot ' + (status === '正常' ? 'ok' : status === '今天有问题' ? 'warn' : status === '连续两天有问题' ? 'bad' : 'unknown');
      dot.textContent = status === '正常' ? '系统正常' : status;
    }
    if (status === '正常') {
      banner.hidden = true;
      return;
    }
    banner.hidden = false;
    banner.className = 'banner' + (status === '连续两天有问题' ? ' error' : status === '未知' ? ' grey' : '');
    var detail = '';
    var checks = health.checks || {};
    function checkLine(label, c) {
      if (!c) return '';
      return '<li><b>' + esc(label) + '：</b>' + esc(c.status || '') +
        (c.detail ? '——' + esc(c.detail) : '') + '</li>';
    }
    detail += checkLine('AI 轨道是否停更', checks.ai_track_stale);
    detail += checkLine('AI 简报是否降级', checks.llm_degraded);
    detail += checkLine('研报是否缺只', checks.reports_missing);
    detail += checkLine('竞价池是否过期', checks.auction_pool_stale);
    var runs = checks.runs || {};
    var runNames = { auction: '09:21 竞价', fill: '09:25 补量', intraday: '14:30 尾盘', analysis: '18:07 研报', picks: '18:37 选股' };
    Object.keys(runNames).forEach(function (k) {
      var r = runs[k];
      if (!r) return;
      detail += '<li><b>' + runNames[k] + '：</b>' + esc(r.status || '') +
        (r.detail ? '——' + esc(r.detail) : '') + '</li>';
    });
    var title = status === '连续两天有问题' ? '连续两天：' : '';
    banner.innerHTML = '<b>系统状态：' + esc(status) + '</b> ' + esc(title + (health.note || '')) +
      (detail ? '<details><summary>查看明细</summary><ul>' + detail + '</ul></details>' : '');
  }

  /* 仓位页 HRP 试验卡片：独立卡片，跟半凯利建议分开，标“试验中”。 */
  function renderHrp(hrp) {
    var box = $('hrp-box');
    if (!box) return;
    if (!hrp) {
      box.innerHTML = '<p class="muted">HRP 权重暂无数据（等 19:22 重建跑过）。</p>';
      return;
    }
    var explain = 'HRP 权重是组合内占比（篮子里各占百分之几），不是账户仓位；' +
      '半凯利是逐只占账户比例、单只 <5%、单笔 ≤2% 封顶，两者口径不同，' +
      '不能直接对比、不能相加。只用过去收益的协方差、不预测收益；权重只是建议，绝不自动交易。';
    var html = '';
    if (hrp.weights) {
      if (hrp.note) html += '<p>' + esc(hrp.note) + '</p>';
      var names = {};
      var strategies = ((state.data && state.data.picks) || {}).strategies || [];
      strategies.forEach(function (s) {
        (s.picks || []).forEach(function (p) {
          if (p.code && p.name && !names[p.code]) names[p.code] = p.name;
        });
      });
      var codes = Object.keys(hrp.weights);
      html += '<div class="table-scroll"><table><tr><th>代码</th><th>组合内权重</th></tr>' +
        codes.map(function (code) {
          var w = hrp.weights[code];
          var label = names[code] ? code + ' ' + names[code] : code;
          return '<tr><td><b>' + esc(label) + '</b></td><td>' +
            (w == null ? '—' : (Math.round(w * 1000) / 10) + '%') + '</td></tr>';
        }).join('') + '</table></div>';
      html += '<p class="muted small">交易日：' + esc(hrp.trade_date || '') + '。</p>';
    } else {
      var reason = hrp.note || '';
      var idx = reason.indexOf('本次未算出权重：');
      if (idx >= 0) reason = reason.slice(idx + '本次未算出权重：'.length);
      html += '<p>' + explain + '</p>';
      html += '<p class="muted">HRP 权重暂无：' + esc(reason) + '</p>';
    }
    box.innerHTML = html;
  }

  /* ---------------- 自选股管理 ---------------- */

  /* 新加的代码在数据里还没有中文名，分三层补：
   * 1. 本页已有数据（今日选股、研报）里找，不用联网，立刻就有；
   * 2. 行情接口链：新浪 → 腾讯 → 东财（script 标签 JSONP，不受跨域限制，
   *    都是 GBK 编码，必须标 charset，否则名字乱码）。新浪在他浏览器上
   *    返回 Forbidden，所以只靠新浪不够；三家依次试，哪个通了用哪个。
   * 3. 查到的名字记到 localStorage，刷新后在数据追上之前也显示得出。
   * 哪个都拉不到就保持只显示代码，不报错。 */
  function marketPrefix(code) {
    var first = code.charAt(0);
    if (first === '6') return 'sh';
    if (first === '8' || first === '4') return 'bj';
    return 'sz';
  }

  function emSecid(code) {
    var first = code.charAt(0);
    if (first === '6') return '1.' + code;
    if (code.slice(0, 2) === '43' || code.slice(0, 2) === '92') return '116.' + code;
    return '0.' + code;
  }

  function saveWatchlistNames() {
    try {
      var keep = {};
      state.watchlist.forEach(function (c) {
        if (state.watchlistNames[c]) keep[c] = state.watchlistNames[c];
      });
      localStorage.setItem(LS_WATCHLIST_NAMES, JSON.stringify(keep));
    } catch (e) {}
  }

  function resolveWatchlistNames() {
    var missing = state.watchlist.filter(function (c) { return !state.watchlistNames[c]; });
    if (!missing.length) return;
    // 1. 本地数据：研报 + 今日选股
    var changed = false;
    missing = missing.filter(function (c) {
      var name = '';
      if (state.data && state.data.reports && state.data.reports[c]) name = state.data.reports[c].name || '';
      if (!name && state.data && state.data.picks && state.data.picks.strategies) {
        state.data.picks.strategies.some(function (s) {
          return (s.picks || []).some(function (p) {
            if (p.code === c) { name = p.name || ''; return true; }
            return false;
          });
        });
      }
      if (name) { state.watchlistNames[c] = name; changed = true; return false; }
      return true;
    });
    if (changed) { renderWatchlist(); saveWatchlistNames(); }
    if (!missing.length) return;
    // 2. 行情接口链：新浪（批量）→ 腾讯（批量）→ 东财（逐只）
    var queue = missing.slice();
    var attempt = 0;
    function tryNext() {
      if (!queue.length) return;
      var source = attempt++;
      if (source > 2) return;
      if (source === 2) { tryEastmoney(0); return; }
      var list = queue.slice();
      var script = document.createElement('script');
      var done = false;
      function finish() {
        if (done) return;
        done = true;
        if (script.parentNode) script.parentNode.removeChild(script);
        var got = false;
        list.forEach(function (c) {
          var name = '';
          if (source === 0) {
            var raw = window['hq_str_' + marketPrefix(c) + c];
            if (typeof raw === 'string') name = raw.split(',')[0];
          } else {
            var v = window['v_' + marketPrefix(c) + c];
            if (typeof v === 'string') name = v.split('~')[1] || '';
          }
          if (name) { state.watchlistNames[c] = name; got = true; }
        });
        queue = queue.filter(function (c) { return !state.watchlistNames[c]; });
        if (got) { renderWatchlist(); saveWatchlistNames(); }
        if (queue.length) tryNext();
      }
      script.charset = 'gbk';
      if (source === 0) {
        script.src = 'https://hq.sinajs.cn/list=' + list.map(function (c) { return marketPrefix(c) + c; }).join(',');
      } else {
        script.src = 'https://qt.gtimg.cn/q=' + list.map(function (c) { return marketPrefix(c) + c; }).join(',');
      }
      script.onload = finish;
      script.onerror = finish;
      document.head.appendChild(script);
      setTimeout(finish, 5000);
    }
    function tryEastmoney(i) {
      if (i >= queue.length) return;
      var c = queue[i];
      var key = '__emcb_' + c;
      var script = document.createElement('script');
      var done = false;
      window[key] = function (d) {
        if (d && d.data && d.data.f58) state.watchlistNames[c] = d.data.f58;
      };
      function finish() {
        if (done) return;
        done = true;
        if (script.parentNode) script.parentNode.removeChild(script);
        try { delete window[key]; } catch (e) { window[key] = undefined; }
        var got = !!state.watchlistNames[c];
        if (got) { renderWatchlist(); saveWatchlistNames(); }
        tryEastmoney(i + 1);
      }
      script.charset = 'gbk';
      script.src = 'https://push2.eastmoney.com/api/qt/stock/get?secid=' + emSecid(c) + '&fields=f58,f57&cb=' + key;
      script.onload = finish;
      script.onerror = finish;
      document.head.appendChild(script);
      setTimeout(finish, 5000);
    }
    tryNext();
  }

  function renderWatchlist() {
    var box = $('watchlist-list');
    box.innerHTML = state.watchlist.length
      ? state.watchlist.map(function (code, i) {
          var name = state.watchlistNames[code] || '';
          var label = name ? code + ' ' + name : code;
          return '<span class="chip">' + esc(label) +
            ' <button type="button" data-i="' + i + '" class="chip-x" title="移除">×</button></span>';
        }).join('')
      : '<p class="muted">自选股为空。</p>';
    box.querySelectorAll('.chip-x').forEach(function (btn) {
      btn.addEventListener('click', function () {
        state.watchlist.splice(Number(btn.getAttribute('data-i')), 1);
        renderWatchlist();
      });
    });
  }

  function gh(path, options) {
    options = options || {};
    options.headers = Object.assign({
      'Accept': 'application/vnd.github+json',
      'X-GitHub-Api-Version': '2022-11-28',
    }, options.headers || {});
    if (state.pat) options.headers['Authorization'] = 'Bearer ' + state.pat;
    return fetch(API + path, options).then(function (r) {
      if (!r.ok) {
        return r.json().catch(function () { return {}; }).then(function (body) {
          throw new Error('GitHub API ' + r.status + '：' + (body.message || '请求失败'));
        });
      }
      if (r.status === 204) return null;
      return r.json();
    });
  }

  function needPat() {
    if (!state.pat) {
      $('watchlist-msg').textContent = '先在设置里贴 GitHub 令牌，才能改自选股。';
      openSettings();
      return true;
    }
    return false;
  }

  function saveWatchlist() {
    if (needPat()) return;
    var msg = $('watchlist-msg');
    var value = state.watchlist.join(',');
    msg.textContent = '正在加密并写回仓库…';
    if (typeof window.sodium === 'undefined') {
      msg.textContent = '加密库（libsodium）没加载出来，检查网络后刷新再试。';
      return;
    }
    window.sodium.ready.then(function () {
      var sodium = window.sodium;
      return gh('/repos/' + state.owner + '/' + state.repo + '/actions/secrets/public-key')
        .then(function (pub) {
          var key = sodium.from_base64(pub.key, sodium.base64_variants.ORIGINAL);
          var sealed = sodium.crypto_box_seal(
            sodium.from_string(value), key);
          var encrypted = sodium.to_base64(sealed, sodium.base64_variants.ORIGINAL);
          return gh('/repos/' + state.owner + '/' + state.repo + '/actions/secrets/STOCK_LIST', {
            method: 'PUT',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ encrypted_value: encrypted, key_id: pub.key_id }),
          });
        });
    }).then(function () {
      try { localStorage.setItem(LS_WATCHLIST, JSON.stringify(state.watchlist)); } catch (e) {}
      msg.textContent = '已保存到仓库 STOCK_LIST，下次定时运行生效。页面现在显示的就是你刚保存的名单。';
    }).catch(function (e) {
      msg.textContent = '保存失败：' + e.message + '（令牌需要 repo 权限；令牌本身没有被发到别处）';
    });
  }

  function triggerWorkflow(file, inputs, label) {
    if (needPat()) return;
    var msg = $('watchlist-msg');
    msg.textContent = '正在触发' + label + '…';
    gh('/repos/' + state.owner + '/' + state.repo + '/actions/workflows/' + file + '/dispatches', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ ref: 'main', inputs: inputs || {} }),
    }).then(function () {
      msg.textContent = label + '已触发，去仓库 Actions 页看进度（一般要几分钟到十几分钟）。';
    }).catch(function (e) {
      msg.textContent = '触发失败：' + e.message;
    });
  }

  /* ---------------- 历史切换 ---------------- */

  function loadHistory() {
    loadJson('data/history.json').then(function (h) {
      var sel = $('history-select');
      var dates = (h.dates || []).slice().reverse();
      sel.innerHTML = dates.map(function (d) {
        return '<option value="' + esc(d) + '"' + (d === (state.data && state.data.trade_date) ? ' selected' : '') + '>' + esc(d) + '</option>';
      }).join('');
      if (!dates.length) sel.innerHTML = '<option>暂无历史</option>';
    }).catch(function () {
      $('history-select').innerHTML = '<option>暂无历史</option>';
    });
  }

  /* ---------------- 设置 ---------------- */

  var dlg = $('settings-dialog');
  function openSettings() {
    $('set-owner').value = state.owner;
    $('set-repo').value = state.repo;
    $('set-pat').value = state.pat;
    $('settings-msg').textContent = '';
    if (typeof dlg.showModal === 'function') dlg.showModal();
  }

  /* ---------------- 启动 ---------------- */

  // 临时查股：总览页输代码即查，不用等服务器跑。行情三个源轮着试
  // （腾讯 → 东财 → 新浪），哪个通了用哪个；结论阈值和开盘复核同一套。
  function stockCheckPeriod() {
    var now = new Date();
    var mins = now.getHours() * 60 + now.getMinutes();
    if (mins >= 9 * 60 + 15 && mins <= 9 * 60 + 25) return 'auction';
    if ((mins >= 9 * 60 + 30 && mins <= 11 * 60 + 30) || (mins >= 13 * 60 && mins <= 15 * 60)) return 'trading';
    return 'closed';
  }
  function stockCheckVerdict(pct) {
    if (pct > 5.0) return { text: '高开勿追', cls: 'chase', note: '开盘涨幅已吃掉预期，不追。' };
    if (pct > 3.0) return { text: '谨慎，减半', cls: 'half', note: '高开较多，减半参与。' };
    if (pct >= -2.0) return { text: '值得入', cls: 'good', note: '在买入区间内。' };
    return { text: '跳空走弱，谨慎', cls: 'weak', note: '低开，先查有无利空再决定。' };
  }
  function stockCheckSymbol(code) {
    return (code.charAt(0) === '6' ? 'sh' : 'sz') + code;
  }
  function stockCheckTencent(code, cb) {
    var sym = stockCheckSymbol(code);
    var script = document.createElement('script');
    var done = false;
    var timer = setTimeout(function () { finish(null, '腾讯超时'); }, 10000);
    function finish(q, err) {
      if (done) return;
      done = true;
      clearTimeout(timer);
      if (script.parentNode) script.parentNode.removeChild(script);
      cb(q, err);
    }
    script.onerror = function () { finish(null, '腾讯不通'); };
    script.onload = function () {
      try {
        var raw = window['v_' + sym];
        if (!raw) return finish(null, '腾讯返回空');
        var f = String(raw).split('~');
        if (f.length < 7) return finish(null, '腾讯格式不对');
        var price = parseFloat(f[3]), prev = parseFloat(f[4]), vol = parseInt(parseFloat(f[6]), 10);
        if (!isFinite(price) || !isFinite(prev)) return finish(null, '腾讯价格不对');
        var pct = null, qt = null;
        for (var i = 0; i < f.length; i++) {
          if (/^\d{14}$/.test(f[i] || '')) {
            qt = f[i].slice(8, 10) + ':' + f[i].slice(10, 12);
            var v = parseFloat(f[i + 2]);
            if (isFinite(v)) pct = v;
            break;
          }
        }
        if (pct == null) pct = Math.round((price - prev) / prev * 10000) / 100;
        finish({ code: f[2], name: f[1], price: price, prevClose: prev, open: parseFloat(f[5]) || null, volume: vol, changePct: pct, quoteTime: qt, source: '腾讯' });
      } catch (e) { finish(null, '腾讯解析失败'); }
    };
    script.src = 'https://qt.gtimg.cn/q=' + sym + '&_=' + Date.now();
    document.head.appendChild(script);
  }
  function stockCheckEastmoney(code, cb) {
    var secid = (code.charAt(0) === '6' ? '1.' : '0.') + code;
    var url = 'https://push2.eastmoney.com/api/qt/stock/get?secid=' + secid +
      '&fields=f43,f44,f45,f46,f47,f57,f58,f60,f168,f169&_=' + Date.now();
    var timer = setTimeout(function () { cb(null, '东财超时'); }, 10000);
    fetch(url).then(function (r) { return r.json(); }).then(function (j) {
      clearTimeout(timer);
      var d = j && j.data;
      if (!d || d.f43 == null) return cb(null, '东财返回空');
      var price = parseFloat(d.f43), prev = parseFloat(d.f60);
      if (!isFinite(price) || !isFinite(prev)) return cb(null, '东财价格不对');
      var pct = parseFloat(d.f168);
      if (!isFinite(pct)) pct = Math.round((price - prev) / prev * 10000) / 100;
      cb({ code: d.f57, name: d.f58, price: price, prevClose: prev, open: parseFloat(d.f46) || null, volume: parseInt(d.f47, 10), changePct: pct, quoteTime: null, source: '东财' });
    }).catch(function () {
      clearTimeout(timer);
      cb(null, '东财不通');
    });
  }
  function stockCheckSina(code, cb) {
    var sym = stockCheckSymbol(code);
    var script = document.createElement('script');
    var done = false;
    var timer = setTimeout(function () { finish(null, '腾讯、东财、新浪三个行情源都不通，换个网络或等会再查'); }, 10000);
    function finish(q, err) {
      if (done) return;
      done = true;
      clearTimeout(timer);
      if (script.parentNode) script.parentNode.removeChild(script);
      cb(q, err);
    }
    script.onerror = function () { finish(null, '腾讯、东财、新浪三个行情源都不通，换个网络或等会再查'); };
    script.onload = function () {
      try {
        var raw = window['hq_str_' + sym];
        if (!raw) return finish(null, '腾讯、东财、新浪三个行情源都不通，换个网络或等会再查');
        var f = String(raw).split(',');
        if (f.length < 9) return finish(null, '新浪格式不对');
        var price = parseFloat(f[3]), prev = parseFloat(f[2]);
        if (!isFinite(price) || !isFinite(prev)) return finish(null, '新浪价格不对');
        var pct = Math.round((price - prev) / prev * 10000) / 100;
        finish({ code: code, name: f[0], price: price, prevClose: prev, open: parseFloat(f[1]) || null, volume: parseInt(parseFloat(f[8]), 10), changePct: pct, quoteTime: null, source: '新浪' });
      } catch (e) { finish(null, '新浪解析失败'); }
    };
    script.src = 'https://hq.sinajs.cn/list=' + sym + '&_=' + Date.now();
    document.head.appendChild(script);
  }
  function stockCheckAvg5Volume(code, cb) {
    // 5 日均量：用东财日 K 接口（push2his）。它带 Access-Control-Allow-Origin: *，
    // 浏览器 fetch 能读。之前用的新浪日 K 接口不带这个头，浏览器跨域直接拦住，
    // 所以量比永远取不到（curl 能通是因为 curl 不管跨域）。
    // 东财日 K 的成交量（f56）单位是手，和腾讯实时行情的量（手）一致，直接相比，不用换算。
    var secid = (code.charAt(0) === '6' ? '1.' : '0.') + code;
    var now = new Date();
    function fmt(d) {
      return d.getFullYear() + ('0' + (d.getMonth() + 1)).slice(-2) + ('0' + d.getDate()).slice(-2);
    }
    var end = fmt(now);
    var beg = fmt(new Date(now.getTime() - 21 * 86400000));
    var url = 'https://push2his.eastmoney.com/api/qt/stock/kline/get?secid=' + secid +
      '&klt=101&fqt=1&beg=' + beg + '&end=' + end +
      '&fields1=f1,f2,f3,f4,f5,f6&fields2=f51,f52,f53,f54,f55,f56,f57&lmt=120&_=' + Date.now();
    var timer = setTimeout(function () { cb(null); }, 10000);
    fetch(url).then(function (r) { return r.json(); }).then(function (j) {
      clearTimeout(timer);
      var ks = j && j.data && j.data.klines;
      if (!Array.isArray(ks) || !ks.length) return cb(null);
      var vols = ks.slice(-5).map(function (s) {
        var v = parseFloat(String(s).split(',')[5]);
        return isFinite(v) ? v : null;
      }).filter(function (v) { return v != null; });
      if (!vols.length) return cb(null);
      cb(vols.reduce(function (a, b) { return a + b; }, 0) / vols.length);
    }).catch(function () {
      clearTimeout(timer);
      cb(null);
    });
  }
  function stockCheckRender(q, ratio) {
    var per = stockCheckPeriod();
    var v = stockCheckVerdict(q.changePct);
    var pctCls = q.changePct >= 0 ? 'up' : 'down';
    var pctText = (q.changePct >= 0 ? '+' : '') + q.changePct.toFixed(2) + '%';
    // 昨晚选股有没有这只？有就把得分带上（和开盘复核标题上的一样）。
    var scoreText = '';
    if (state.data && state.data.picks && state.data.picks.strategies) {
      outer: for (var si = 0; si < state.data.picks.strategies.length; si++) {
        var sp = state.data.picks.strategies[si].picks || [];
        for (var pi = 0; pi < sp.length; pi++) {
          if (sp[pi].code === q.code && sp[pi].final_score != null) {
            scoreText = ' · 昨晚选股得分 ' + Number(sp[pi].final_score).toFixed(2);
            break outer;
          }
        }
      }
    }
    var html = '<h3 style="margin:8px 0 2px">' + esc(q.name) + ' <span class="muted">' + esc(q.code) + '</span></h3>'
      + '<p class="muted small">行情时间 ' + esc(q.quoteTime || '—') + ' · 行情来源 ' + esc(q.source || '—') + ' · ' + esc(per === 'auction' ? '竞价' : per === 'trading' ? '盘中' : '收盘后') + esc(scoreText) + '</p>'
      + '<div class="kpis">'
      + '<div class="kpi"><div class="num ' + pctCls + '">' + q.price.toFixed(2) + '</div><div class="lbl">现价（元）</div></div>'
      + '<div class="kpi"><div class="num ' + pctCls + '">' + pctText + '</div><div class="lbl">涨跌幅</div></div>'
      + '<div class="kpi"><div class="num">' + q.prevClose.toFixed(2) + '</div><div class="lbl">昨收（元）</div></div>'
      + '<div class="kpi"><div class="num">' + (ratio == null ? '—' : ratio.toFixed(2)) + '</div><div class="lbl">量比' + (ratio == null ? '（未取到）' : '') + '</div></div>'
      + '</div>';
    if (per === 'auction' || per === 'trading') {
      html += '<div class="verdict ' + v.cls + '">' + (per === 'auction' ? '结论：' : '按当前价：') + v.text + '</div>'
        + '<p>' + (per === 'auction' ? '竞价 ' : '现价 ') + q.price.toFixed(2) + ' 元（昨收 ' + q.prevClose.toFixed(2) + ' 元），' + pctText
        + '；' + (per === 'auction' ? '竞价量 ' + q.volume + ' 手' : '成交量 ' + q.volume + ' 手')
        + (ratio == null ? '，量比未取到。' : '，量比 ' + ratio.toFixed(2) + '。')
        + v.note
        + (ratio != null && q.changePct > 0 ? (ratio > 2 ? '资金强。' : ratio < 1 ? '量能不足。' : '') : '')
        + '</p>';
      if (per === 'trading') html += '<p class="muted small">盘中价格一直在变，这个结论只按当前价算，仅供参考；想等稳一点的结论，看次日 09:21 的开盘复核。</p>';
    } else {
      html += '<p class="muted">已收盘。现在查只能看到收盘价，给不了“能不能入”的结论——等下一个交易日 09:15–09:25 竞价时再查，或者看这只票的研报。</p>';
    }
    if (state.data && state.data.reports && state.data.reports[q.code]) {
      var r = state.data.reports[q.code];
      html += '<div class="tag"><b>自选股研报（' + esc(state.data.reports_date || '') + '）：</b>评分 ' + esc(r.score) + '，建议：' + esc(r.advice || '—') + '。点标题看完整报告。</div>';
    } else {
      html += '<p class="muted small">这只票不在自选股里，没有研报。想长期跟踪它，可以在回测标签的自选股管理里加上。</p>';
    }
    $('stock-check-result').innerHTML = html;
  }
  function runStockCheck(code) {
    code = (code || '').replace(/\D/g, '').slice(0, 6);
    if (!/^\d{6}$/.test(code)) {
      $('stock-check-result').innerHTML = '<p>请输入 6 位股票代码，如 600519。</p>';
      return;
    }
    $('stock-check-result').innerHTML = '<p class="muted">正在拉 ' + esc(code) + ' 的实时行情…</p>';
    stockCheckTencent(code, function (q, err) {
      if (q) return stockCheckAfterQuote(q);
      stockCheckEastmoney(code, function (q2, err2) {
        if (q2) return stockCheckAfterQuote(q2);
        stockCheckSina(code, function (q3, err3) {
          if (!q3) {
            $('stock-check-result').innerHTML = '<p>查不到：' + esc(err3 || '行情未取到') + '。换个代码试试，或等会再查。</p>';
            return;
          }
          stockCheckAfterQuote(q3);
        });
      });
    });
    function stockCheckAfterQuote(q) {
      if (stockCheckPeriod() === 'closed') return stockCheckRender(q, null);
      stockCheckAvg5Volume(code, function (avg) {
        // 均量和实时量都是手，直接相比。之前这里多除了一个 100（新浪日 K 是股才要除，
        // 东财日 K 已经是手），就算取到了量比也会小 100 倍。
        var ratio = (avg && q.volume) ? (q.volume / avg) : null;
        stockCheckRender(q, ratio);
      });
    }
  }

  // 标签页切换：点哪个标签，显示哪个板块，其他的藏起来。默认总览。
  // 记住上次点的标签（只存在你自己浏览器里），下次打开还是那个标签。
  var TAB_KEY = 'qp_active_tab';
  function showTab(id) {
    var tabs = document.querySelectorAll('#tabs .tab');
    tabs.forEach(function (b) {
      var on = b.getAttribute('data-tab') === id;
      b.classList.toggle('active', on);
      b.setAttribute('aria-selected', on ? 'true' : 'false');
    });
    document.querySelectorAll('.tab-panel').forEach(function (p) {
      p.classList.toggle('active', p.id === 'panel-' + id);
    });
    try { localStorage.setItem(TAB_KEY, id); } catch (e) {}
    window.scrollTo(0, 0);
  }
  document.querySelectorAll('#tabs .tab').forEach(function (b) {
    b.addEventListener('click', function () { showTab(b.getAttribute('data-tab')); });
  });
  try {
    var savedTab = localStorage.getItem(TAB_KEY);
    if (savedTab && document.getElementById('panel-' + savedTab)) showTab(savedTab);
  } catch (e) {}

  $('btn-stock-check').addEventListener('click', function () { runStockCheck($('stock-check-code').value); });
  $('stock-check-code').addEventListener('keydown', function (e) { if (e.key === 'Enter') runStockCheck(e.target.value); });

  $('btn-refresh').addEventListener('click', function () {
    setStatus('刷新中…');
    loadLatest().then(render).catch(function (e) { showError(e.message); });
  });
  $('btn-settings').addEventListener('click', openSettings);
  $('btn-close-settings').addEventListener('click', function () { dlg.close(); });
  $('btn-save-settings').addEventListener('click', function () {
    state.owner = $('set-owner').value.trim() || 'HePazz';
    state.repo = $('set-repo').value.trim() || 'quant-platform';
    state.pat = $('set-pat').value.trim();
    localStorage.setItem(LS_OWNER, state.owner);
    localStorage.setItem(LS_REPO, state.repo);
    if (state.pat) localStorage.setItem(LS_PAT, state.pat);
    else localStorage.removeItem(LS_PAT);
    $('settings-msg').textContent = '已保存（令牌只存在这个浏览器里）。';
  });
  $('btn-clear-pat').addEventListener('click', function () {
    state.pat = '';
    localStorage.removeItem(LS_PAT);
    $('set-pat').value = '';
    $('settings-msg').textContent = '令牌已清除。';
  });
  $('btn-test-pat').addEventListener('click', function () {
    state.pat = $('set-pat').value.trim();
    if (!state.pat) { $('settings-msg').textContent = '先贴令牌。'; return; }
    $('settings-msg').textContent = '正在测试…';
    gh('/user').then(function (u) {
      $('settings-msg').textContent = '令牌有效，登录账号是 ' + (u.login || '未知') + '。';
    }).catch(function (e) {
      $('settings-msg').textContent = '测试失败：' + e.message;
    });
  });
  $('btn-add-code').addEventListener('click', function () {
    var input = $('new-code');
    var code = input.value.trim();
    if (!/^\d{6}$/.test(code)) {
      $('watchlist-msg').textContent = '代码要 6 位数字，如 000001。';
      return;
    }
    if (state.watchlist.indexOf(code) === -1) state.watchlist.push(code);
    input.value = '';
    renderWatchlist();
    resolveWatchlistNames();
  });
  $('btn-save-watchlist').addEventListener('click', saveWatchlist);
  $('btn-run-analysis').addEventListener('click', function () {
    triggerWorkflow('daily-analysis.yml', { mode: 'full' }, '每日分析');
  });
  $('btn-run-picks').addEventListener('click', function () {
    triggerWorkflow('daily-picks.yml', { markets: 'cn' }, '每日选股');
  });
  $('history-select').addEventListener('change', function (e) {
    var date = e.target.value;
    if (!date || date === '暂无历史') return;
    loadJson('data/days/' + date + '.json').then(render).catch(function (err) {
      showError(err.message);
    });
  });

  loadLatest().then(render).catch(function (e) {
    showError('数据还没生成：' + e.message + '（等第一次定时任务跑完，或点设置检查仓库名。）');
    renderWatchlist();
  });
  loadHistory();
})();
