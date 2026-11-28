/**
 * TradingView 图表模块(chananalyzer 版) — 移植自 chanlun-pro charts.js 并适配
 *
 * 依赖(由 loadTvChartAssets() 懒加载):
 *   /static/datafeeds/udf/dist/bundle.js   魔改版 datafeed(缠论数据经 bars_result 透传)
 *   /static/charting_library/              TradingView 图表库(商业授权,不进 git)
 *
 * 协议: 后端 /tv/*(web/tv.py, cookie 认证)。
 *   缠论字段 fxs/bis/xds/bi_zss/bcs/mmds 随 /tv/history 响应返回,
 *   datafeed 魔改版将其合并进 bars_result 缓存,本模块订阅事件后取出绘制。
 *
 * 相对 chanlun-pro 原版的裁剪:
 *   - 移除 layui/jQuery 依赖(删除标记按钮)、AI预测、自选股、自定义 Pine 指标
 *   - Utils.* 换成本模块内 localStorage 封装
 *   - 图表布局走 TV localStorage(后端无 /tv/charts 存储端点)
 *
 * 用法: TVChart.open('000001')   // 打开/切换股票
 */
(function () {
  "use strict";

  var LS_KEY_INTERVAL = "tv_interval";
  var LS_KEY_THEME = "tv_theme";

  var CHART_CONFIG = {
    COLORS: {
      DING: "#FA8072",
      DI: "#1E90FF",
      BI: "#708090",
      XD: "#00BFFF",
      ZSD: "#FFA710",
      BI_ZSS: "#708090",
      XD_ZSS: "#00BFFF",
      ZSD_ZSS: "#FFA710",
      BCS: "#D1D4DC",
      BC_TEXT: "#fccbcd",
      MMD_UP: "#FA8072",
      MMD_DOWN: "#1E90FF",
    },
    LINE_STYLES: { SOLID: 0, DOTTED: 1, DASHED: 2 },
    CHART_TYPES: ["fxs", "bis", "xds", "zsds", "bi_zss", "xd_zss", "zsd_zss", "bcs", "mmds"],
  };

  function debounce(func, wait) {
    var timeout;
    return function () {
      var args = arguments, self = this;
      clearTimeout(timeout);
      timeout = setTimeout(function () { func.apply(self, args); }, wait);
    };
  }

  var ChartUtils = {
    createShape: function (chart, points, options) {
      options = options || {};
      var config = Object.assign(
        {
          lock: true,
          disableSelection: true,
          disableSave: true,
          disableUndo: true,
          showInObjectsTree: false,
          overrides: {},
        },
        options
      );
      return config.shape === "trend_line" || config.shape === "rectangle" || config.shape === "circle"
        ? chart.createMultipointShape(points, config)
        : chart.createShape(points, config);
    },

    createFxShape: function (chart, fx, options) {
      options = options || {};
      var color = fx.text === "ding" ? CHART_CONFIG.COLORS.DING : CHART_CONFIG.COLORS.DI;
      return this.createShape(chart, fx.points, {
        shape: "circle",
        overrides: Object.assign(
          { backgroundColor: color, color: color, linewidth: 4 },
          options.overrides || {}
        ),
      });
    },

    createLineShape: function (chart, line, options) {
      options = options || {};
      var extra = options.overrides || {};
      var ls = parseInt(line.linestyle, 10);
      ls = ls === 1 || ls === 2 ? ls : 0;
      var merged = Object.assign(
        {
          linestyle: ls,
          linewidth: options.linewidth || 1,
          linecolor: options.color || CHART_CONFIG.COLORS.BI,
        },
        extra
      );
      var rest = Object.assign({}, options);
      delete rest.overrides;
      delete rest.linewidth;
      delete rest.color;
      return this.createShape(chart, line.points, Object.assign(rest, {
        shape: "trend_line",
        overrides: merged,
      }));
    },

    createZhongshuShape: function (chart, zs, options) {
      options = options || {};
      var color = options.color || CHART_CONFIG.COLORS.BI;
      var rest = Object.assign({}, options);
      delete rest.overrides;
      delete rest.linewidth;
      delete rest.color;
      return this.createShape(chart, zs.points, Object.assign(rest, {
        shape: "rectangle",
        overrides: Object.assign(
          {
            linestyle: parseInt(zs.linestyle, 10) || 0,
            linewidth: 1,
            linecolor: color,
            backgroundColor: color,
            transparency: 95,
            color: color,
            "trendline.linecolor": color,
            fillBackground: true,
            filled: true,
          },
          options.overrides || {}
        ),
      }));
    },

    createMmdShape: function (chart, mmd, options) {
      options = options || {};
      var isBuy = String(mmd.text).indexOf("B") !== -1;
      var color = isBuy ? CHART_CONFIG.COLORS.MMD_UP : CHART_CONFIG.COLORS.MMD_DOWN;
      return this.createShape(chart, mmd.points, {
        shape: isBuy ? "arrow_up" : "arrow_down",
        text: mmd.text,
        overrides: Object.assign(
          { markerColor: color, backgroundColor: color, color: color, fontsize: 12, transparency: 80 },
          options.overrides || {}
        ),
      });
    },

    createBcShape: function (chart, bc, options) {
      options = options || {};
      return this.createShape(chart, bc.points, {
        shape: "balloon",
        text: bc.text,
        overrides: Object.assign(
          {
            markerColor: CHART_CONFIG.COLORS.BCS,
            backgroundColor: CHART_CONFIG.COLORS.BCS,
            textColor: CHART_CONFIG.COLORS.BC_TEXT,
            transparency: 70,
            backgroundTransparency: 70,
            fontsize: 12,
          },
          options.overrides || {}
        ),
      });
    },
  };

  // ==================== 图表布局云同步(后端 /tv/1.1/charts,按登录用户隔离) ====================

  var CloudSync = {
    api: function (path, opts) {
      return fetch("/tv/1.1/" + path, Object.assign({ credentials: "same-origin" }, opts))
        .then(function (r) { return r.json(); });
    },
    save: function (name, content, symbol, resolution, id) {
      var body = new URLSearchParams({
        name: name, content: content, symbol: symbol || "", resolution: resolution || "",
      });
      var q = "client=chananalyzer" + (id ? "&chart=" + id : "");
      return CloudSync.api("charts?" + q, { method: "POST", body: body });
    },
    list: function () {
      return CloudSync.api("charts?client=chananalyzer").then(function (d) { return d.data || []; });
    },
    get: function (id) {
      return CloudSync.api("charts?client=chananalyzer&chart=" + id);
    },
    remove: function (id) {
      return CloudSync.api("charts?client=chananalyzer&chart=" + id, { method: "DELETE" });
    },
  };

  function ChartManager(containerId) {
    this.id = containerId;
    this.obj_charts = {};
    this.widget = null;
    this.udf_datafeed = null;
    this.chart = null;
    this.currentCode = null;
    this.debouncedDrawChanlun = debounce(this.draw_chanlun.bind(this), 1000);
    this._drawRetryTimer = null;
    this._drawRetryCount = 0;
    this._aiPriceLines = [];   // AI 完全分类价位线(createPriceLine 实体)
    this._pendingAi = null;    // 图表未就绪时缓存的待画数据 {code, classes}
  }

  ChartManager.prototype.init = function (code, market) {
    this.currentCode = code;
    this.currentMarket = market || "a";
    var interval = localStorage.getItem(LS_KEY_INTERVAL) || "1D";
    var theme = localStorage.getItem(LS_KEY_THEME) || "dark";

    this.udf_datafeed = new Datafeeds.UDFCompatibleDatafeed("/tv", 30000);
    this.widget = new TradingView.widget({
      debug: false,
      autosize: true,
      fullscreen: false,
      // 此库版本用 container(选择器字符串); container_id 为新版 API,此版本不识别
      container: this.id,
      symbol: this.currentMarket + ":" + code,
      interval: interval,
      datafeed: this.udf_datafeed,
      library_path: "/static/charting_library/",
      locale: "zh",
      timezone: "Asia/Shanghai",
      theme: theme,
      numeric_formatting: { decimal_sign: "." },
      time_frames: [],
      symbol_search_request_delay: 100,
      auto_save_delay: 5,
      study_count_limit: 100,
      disabled_features: ["go_to_date", "header_saveload"],
      enabled_features: ["seconds_resolution"],
      // 图表布局云同步: 此库版本的内置 save_load 走 TV 账号体系且自定义 storage 协议
      // 已不生效,故隐藏 TV 原生按钮,由工具栏"保存/加载布局"按钮直连后端 REST
    });

    this.setupEventListeners();
    return this;
  };

  ChartManager.prototype.setupEventListeners = function () {
    var manager = this;
    var widget = this.widget;

    widget.onChartReady(function () {
      manager.chart = widget.activeChart();

      manager.chart.onSymbolChanged().subscribe(null, function (symbol) {
        manager.handleSymbolChange(symbol);
      });
      manager.chart.onIntervalChanged().subscribe(null, function (interval) {
        manager.handleIntervalChange(interval);
      });
      manager.chart.onDataLoaded().subscribe(null, function () {
        manager.handleDataLoaded();
      });
      manager.widget.activeChart && widget.activeChart().onVisibleRangeChanged().subscribe(null, function () {
        manager.handleVisibleRangeChange();
      });

      // 图表就绪后补画等待中的 AI 价位线(分析先完成、图表后打开的场景)
      if (manager._pendingAi) {
        var pending = manager._pendingAi;
        manager._pendingAi = null;
        manager.drawAiLines(pending.classes);
      }

      // 注: 不用 widget.headerReady()/createButton 加工具栏按钮——
      // 该路径在此库版本+当前 feature 配置下不再 resolve(headerReady 挂起,按钮静默不出现)。
      // 自定义按钮由页面卡片头部提供(见 index.html 的 tvLayoutBtn)。
    });
  };

  ChartManager.prototype.resetDrawRetry = function () {
    this._drawRetryCount = 0;
    if (this._drawRetryTimer) {
      clearTimeout(this._drawRetryTimer);
      this._drawRetryTimer = null;
    }
  };

  ChartManager.prototype.handleSymbolChange = function (symbol) {
    if (!symbol || !symbol.ticker) return;
    var parts = String(symbol.ticker).split(":");
    var newCode = parts.length === 2 ? parts[1] : this.currentCode;
    var switchedToPending = this._pendingAi && this._pendingAi.code === newCode;
    this.currentCode = newCode;
    this.resetDrawRetry();
    this.clear_draw_chanlun();
    this.clearAiLines();
    // 刚切到 pending 目标标的(分析完成后才打开/切换图表的场景)→ 补画
    if (switchedToPending) {
      var pending = this._pendingAi;
      this._pendingAi = null;
      this.drawAiLines(pending.classes);
    }
    this.debouncedDrawChanlun();
  };

  // ==================== AI 完全分类价位线 ====================

  ChartManager.prototype.clearAiLines = function () {
    this._aiPriceLines.forEach(function (line) {
      try { line.remove(); } catch (e) { /* 图表已重置 */ }
    });
    this._aiPriceLines = [];
  };

  /** 画决策者完全分类的价位线:每类关键位(方向色)+失效价(红虚线加粗)。
   * 只画 AI 给出的硬价位,不构造时间路径(时间推演是伪精确)。 */
  ChartManager.prototype.drawAiLines = function (classes) {
    if (!this.chart || !classes || !classes.length) return;
    this.clearAiLines();
    var manager = this;
    var DIR_COLOR = { up: "#26a69a", down: "#ef5350", range: "#e6b800" };
    var DIR_ARROW = { up: "↑", down: "↓", range: "→" };
    classes.forEach(function (c) {
      var color = DIR_COLOR[c.direction] || DIR_COLOR.range;
      var arrow = DIR_ARROW[c.direction] || "→";
      (c.levels || []).forEach(function (price, i) {
        try {
          manager._aiPriceLines.push(manager.chart.createPriceLine({
            price: price, color: color, lineWidth: 1,
            lineStyle: i === 0 ? 0 : 2,   // 首关键位实线,次位点线
            axisLabelVisible: true,
            title: arrow + c.probability + "% " + c.name + (i > 0 ? " ②" : ""),
          }));
        } catch (e) { /* 单条失败不阻断 */ }
      });
      if (c.invalid != null && !isNaN(c.invalid)) {
        try {
          manager._aiPriceLines.push(manager.chart.createPriceLine({
            price: c.invalid, color: "#ef5350", lineWidth: 2,
            lineStyle: 2,                  // 红虚线加粗 = 失效价
            axisLabelVisible: true,
            title: "✕失效 " + c.name,
          }));
        } catch (e) { /* 单条失败不阻断 */ }
      }
    });
  };

  /** 外部入口:请求在指定标的上画分类线。图表未就绪/标的不符时缓存 pending。 */
  ChartManager.prototype.requestAiLines = function (code, market, classes) {
    if (!this.widget) {
      // 图表还没建:交给 open() 懒加载,ready 后由 pending 钩子补画
      this._pendingAi = { code: code, classes: classes };
      return;
    }
    if (this.currentCode === code && this.chart) {
      this._pendingAi = null;
      this.drawAiLines(classes);
    } else {
      // 图已开但在别的标的上:先切标的,切换完成由 handleSymbolChange 补画
      this._pendingAi = { code: code, classes: classes };
      this.setSymbol(code, market);
    }
  };

  ChartManager.prototype.handleIntervalChange = function (interval) {
    if (!interval) return;
    localStorage.setItem(LS_KEY_INTERVAL, interval);
    this.resetDrawRetry();
    this.clear_draw_chanlun();
    this.debouncedDrawChanlun();
  };

  ChartManager.prototype.handleDataLoaded = function () {
    this.clear_draw_chanlun();
    this.debouncedDrawChanlun();
  };

  ChartManager.prototype.handleVisibleRangeChange = function () {
    this.debouncedDrawChanlun();
  };

  ChartManager.prototype.removeEntityIfExist = function (idPromise) {
    var chart = this.chart;
    return idPromise
      .then(function (_id) {
        try {
          var exists = chart.getAllShapes().some(function (s) { return s.id === _id; });
          if (exists) chart.removeEntity(_id);
        } catch (e) { /* 图表已重置等情况 */ }
      })
      .catch(function () {});
  };

  ChartManager.prototype.clear_draw_chanlun = function () {
    var manager = this;
    Object.keys(this.obj_charts).forEach(function (symbolKey) {
      var chartContainer = manager.obj_charts[symbolKey];
      CHART_CONFIG.CHART_TYPES.forEach(function (type) {
        (chartContainer[type] || []).forEach(function (item) {
          if (item.id && item.id.then) manager.removeEntityIfExist(item.id);
        });
        chartContainer[type] = [];
      });
    });
  };

  ChartManager.prototype.getChartData = function () {
    if (!this.widget || !this.chart) return null;
    var si = this.widget.symbolInterval();
    if (!si) return null;

    var symbolResKey = String(si.symbol).toLowerCase() + String(si.interval).toLowerCase();
    var barsResult =
      this.udf_datafeed && this.udf_datafeed._historyProvider
        ? this.udf_datafeed._historyProvider.bars_result.get(symbolResKey)
        : null;
    if (!barsResult) return null;

    var visibleRange = this.chart.getVisibleRange();
    var from = (visibleRange && visibleRange.from) || 0;
    var symbolKey = si.symbol + "_" + si.interval;
    return { symbolKey: symbolKey, barsResult: barsResult, from: from };
  };

  ChartManager.prototype.initChartContainer = function (symbolKey) {
    if (!this.obj_charts[symbolKey]) {
      this.obj_charts[symbolKey] = {};
      var c = this.obj_charts[symbolKey];
      CHART_CONFIG.CHART_TYPES.forEach(function (t) { c[t] = []; });
    }
    return this.obj_charts[symbolKey];
  };

  ChartManager.prototype.draw_chanlun = function () {
    var chartData = this.getChartData();
    if (!chartData) {
      // 数据未就绪(周期切换后端计算可能超过防抖时间): 限次重试
      if (this._drawRetryCount < 8) {
        this._drawRetryCount++;
        var manager = this;
        this._drawRetryTimer = setTimeout(function () { manager.draw_chanlun(); }, 1000);
      }
      return;
    }
    this._drawRetryCount = 0;

    var symbolKey = chartData.symbolKey;
    var barsResult = chartData.barsResult;
    var from = chartData.from;

    this.clear_draw_chanlun();
    var cc = this.initChartContainer(symbolKey);
    var chart = this.chart;
    var self = this;

    function drawList(type, drawFn) {
      var list = barsResult[type];
      if (!list) return;
      list.forEach(function (item) {
        if (!item || !item.points) return;
        // 线类/中枢/分型的 points 是数组;买卖点(mmds)/背驰(bcs)的 points 是单对象
        var times;
        if (Array.isArray(item.points)) {
          times = item.points.map(function (p) { return (p && p.time) || 0; });
        } else {
          times = [item.points.time];
        }
        // 区间相交过滤: 元素最晚时间 >= 视口左边界即画(超出部分 TV 自行裁剪)。
        // 若按起点过滤,起点在视口外的长中枢/长笔会被整根错误隐藏
        var lastTime = Math.max.apply(null, times);
        if (lastTime >= from) {
          var key = JSON.stringify(item);
          var existed = cc[type].some(function (x) { return x.key === key; });
          if (existed) return;
          cc[type].push({ time: lastTime, key: key, id: drawFn(chart, item) });
        }
      });
    }

    drawList("fxs", function (c, it) { return ChartUtils.createFxShape(c, it); });
    drawList("bis", function (c, it) {
      return ChartUtils.createLineShape(c, it, { color: CHART_CONFIG.COLORS.BI, linewidth: 1 });
    });
    drawList("xds", function (c, it) {
      return ChartUtils.createLineShape(c, it, { color: CHART_CONFIG.COLORS.XD, linewidth: 2 });
    });
    drawList("zsds", function (c, it) {
      return ChartUtils.createLineShape(c, it, { color: CHART_CONFIG.COLORS.ZSD, linewidth: 3 });
    });
    drawList("bi_zss", function (c, it) {
      return ChartUtils.createZhongshuShape(c, it, { color: CHART_CONFIG.COLORS.BI_ZSS });
    });
    drawList("xd_zss", function (c, it) {
      return ChartUtils.createZhongshuShape(c, it, { color: CHART_CONFIG.COLORS.XD_ZSS });
    });
    drawList("zsd_zss", function (c, it) {
      return ChartUtils.createZhongshuShape(c, it, { color: CHART_CONFIG.COLORS.ZSD_ZSS });
    });
    drawList("bcs", function (c, it) { return ChartUtils.createBcShape(c, it); });
    drawList("mmds", function (c, it) { return ChartUtils.createMmdShape(c, it); });
  };

  // ==================== 云端布局对话框(保存/加载/删除) ====================

  ChartManager.prototype.showLayoutDialog = function () {
    var manager = this;
    CloudSync.list().then(function (items) {
      var lines = items.map(function (it, i) {
        var d = new Date((it.timestamp || 0) * 1000);
        var ds = d.toLocaleDateString() + " " + ("0" + d.getHours()).slice(-2) + ":" + ("0" + d.getMinutes()).slice(-2);
        return (i + 1) + ". " + it.name + "  [" + (it.symbol || "") + " " + (it.resolution || "") + " " + ds + "]";
      });
      var msg = lines.length
        ? "云端布局列表:\n" + lines.join("\n") +
          "\n\n输入编号加载(加 d 前缀删除,如 d1);直接输入文字=保存为新布局"
        : "暂无云端布局。\n输入名称保存当前布局";
      var input = window.prompt(msg, "");
      if (input === null) return;
      input = String(input).trim();
      if (!input) return;

      // d+编号 = 删除
      var mDel = /^d(\d+)$/i.exec(input);
      if (mDel) {
        var idxD = parseInt(mDel[1], 10) - 1;
        if (items[idxD]) {
          if (window.confirm("删除布局「" + items[idxD].name + "」?")) {
            CloudSync.remove(items[idxD].id).then(function () { manager.showLayoutDialog(); });
          }
        }
        return;
      }
      // 纯编号 = 加载
      var mLoad = /^(\d+)$/.exec(input);
      if (mLoad) {
        var idx = parseInt(mLoad[1], 10) - 1;
        if (!items[idx]) { window.alert("编号不存在"); return; }
        CloudSync.get(items[idx].id).then(function (d) {
          if (!d || !d.data || !d.data.content) { window.alert("布局内容为空"); return; }
          manager.widget.load(JSON.parse(d.data.content)).catch(function (e) {
            window.alert("加载失败: " + e);
          });
        });
        return;
      }
      // 其他文字 = 保存新布局
      var si = manager.widget.symbolInterval ? manager.widget.symbolInterval() : {};
      manager.widget.save().then(function (json) {
        CloudSync.save(input, JSON.stringify(json), si.symbol || "", String(si.interval || "")).then(function (d) {
          if (d && d.status === "ok") {
            window.alert("已保存: " + input);
          } else {
            window.alert("保存失败");
          }
        });
      });
    }).catch(function () {
      window.alert("云端布局服务不可用(未登录?)");
    });
  };

  ChartManager.prototype.setSymbol = function (code, market) {
    this.currentCode = code;
    this.currentMarket = market || "a";
    this.resetDrawRetry();
    this.clear_draw_chanlun();
    if (this.widget) {
      this.widget.setSymbol(this.currentMarket + ":" + code, localStorage.getItem(LS_KEY_INTERVAL) || "1D");
    }
  };

  // ==================== 资源懒加载 ====================

  var manager = null;
  var pendingAiBootstrap = null;  // 图表脚本加载前的待画分类线(加载完 init 后消费)

  function loadScript(src) {
    return new Promise(function (resolve, reject) {
      var s = document.createElement("script");
      s.src = src;
      s.onload = resolve;
      s.onerror = function () { reject(new Error("加载失败: " + src)); };
      document.head.appendChild(s);
    });
  }

  /**
   * 打开 TV 图表(懒加载资产; 已打开则切换标的)
   * @param code 股票代码,如 '000001';币如 'BTC-USDT'
   * @param market 'a'(默认) / 'binance'
   */
  function open(code, market) {
    market = market || "a";
    var el = document.getElementById("tv_chart_container");
    if (!el) return;
    if (!window.Datafeeds || !window.TradingView) {
      loadScript("/static/datafeeds/udf/dist/bundle.js")
        .then(function () { return loadScript("/static/charting_library/charting_library.standalone.js"); })
        .then(function () {
          if (!manager) {
            manager = new ChartManager("tv_chart_container").init(code, market);
            // init 同步返回,ready 回调在其后触发:此时挂 pending 能被消费
            if (pendingAiBootstrap && pendingAiBootstrap.code === code) {
              manager._pendingAi = pendingAiBootstrap;
            }
            pendingAiBootstrap = null;
          } else {
            manager.setSymbol(code, market);
          }
        })
        .catch(function (e) {
          el.innerHTML = '<div style="padding:40px;color:#e74c3c;text-align:center">图表资源加载失败: ' +
            e.message + '<br>请确认 web/static/charting_library 已放置</div>';
        });
      return;
    }
    if (!manager) manager = new ChartManager("tv_chart_container").init(code, market);
    else manager.setSymbol(code, market);
  }

  // ==================== 对外接口 ====================

  /** 在图表上画 AI 完全分类价位线(图表未开时自动缓存,打开后补画) */
  function drawAi(code, market, classes) {
    if (!manager) {
      // 图表从未打开:先走 open 懒加载流程(内部 init 后 manager 就绪,pending 生效)
      open(code, market);
      if (manager) manager._pendingAi = { code: code, classes: classes };
      else {
        // open 正在异步加载脚本:暂存到模块级,loadScript 完成建 manager 后由 ready 钩子消费
        pendingAiBootstrap = { code: code, classes: classes };
      }
      return;
    }
    manager.requestAiLines(code, market, classes);
  }

  function clearAi() {
    if (manager) { manager.clearAiLines(); manager._pendingAi = null; }
    pendingAiBootstrap = null;
  }

  window.TVChart = { open: open, layouts: layouts, refresh: refresh, drawAi: drawAi, clearAi: clearAi };

  function layouts() {
    if (manager) manager.showLayoutDialog();
  }

  async function refresh() {
    if (manager && manager.widget) {
      // 币: 先让后端绕过冷却增量刷新库缓存,再让TV重拉——否则日线/4H的
      // 进行中bar停在旧快照,resetData 也只是重新读旧库
      try {
        var code = manager.currentCode;
        var res = localStorage.getItem(LS_KEY_INTERVAL) || "1D";
        if (code && manager.currentMarket === "binance") {
          await fetch("/tv/refresh?code=" + encodeURIComponent(code) +
                      "&resolution=" + encodeURIComponent(res),
                      { credentials: "include" });
        }
      } catch (e) { /* 强制刷新失败仍继续重置图表 */ }
      manager.widget.resetCache();
      manager.widget.activeChart().resetData();
    }
  }
})();
